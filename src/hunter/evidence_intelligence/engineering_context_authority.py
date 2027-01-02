"""Repository-owned engineering context authority for implementation tasks.

The authority turns canonical DPM registry knowledge into deterministic,
bounded context before Smart Prompt Machine compilation. It never consumes
Issue/task prose when deciding which defect families apply.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import subprocess
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import Any, Protocol, TypeVar
from weakref import WeakValueDictionary

from hunter.task_scope import TaskScopeContract, path_matches_scope_entry

ENGINEERING_IMPLEMENT_TASK_KEY = "engineering.implement"

DEFAULT_DEFECT_REGISTRY_PATH = Path(__file__).resolve().parents[3] / "docs" / "DEFECT_REGISTRY.json"
ENGINEERING_IMPLEMENT_ROUTE_SURFACES = (
    ".github/",
    ".githooks/",
    ".hunter/",
    "build_backend/",
    "docs/",
    "pyproject.toml",
    "railway.toml",
    "scripts/",
    "src/",
    "tests/",
)
ENGINEERING_CONTEXT_SCHEMA_VERSION = "engineering-context-authority-v2"

#: A fresh agent session inherits repository state, not repository amnesia: it
#: must not restart onboarding-style discovery just because the session
#: restarted. This is a fixed, non-derived rule set -- it does not depend on
#: task text, scope, or the defect registry, so it never affects the
#: deterministic-repeat-compile invariant the callers of `compile()` rely on.
#: Reconciles the general "inspect the repository/branch/PR/architecture at
#: session start" guidance with the no-repository-rediscovery execution rule:
#: both hold, because this scopes what "inspect" means to what this task
#: actually needs, not a general audit.
EXECUTION_DISCIPLINE_RULES: tuple[str, ...] = (
    "Keep Actions run blocks within 21000 UTF-16 units. Pass GitHub expressions via env.",
    "Resume current state. Never restart onboarding or rediscover the architecture.",
    "Read only task-relevant files. Avoid unrelated scans and historical ADR, Issue or PR rereads.",
    "Use focused checks. Never run the full test suite for reassurance.",
    # Permanent owner directive #532, comment 8238412011; shared by direct and adaptive SPM/DPM.
    "Minimum Necessary Complexity: maximize capability with minimum necessary complexity. Before design or "
    "implementation, prove necessity of each component, dependency, contract, test, gate and operation; one "
    "execution responsibility and canonical decision authority per capability, with independent verification. "
    "Remove artificial dependencies, redundant coverage and retired mechanisms at their source. Validate only "
    "necessary actual change impact at the owning stage; repeated cross-stage proof needs independent justification. "
    "Reuse valid signed evidence. Grow knowledge without unnecessary complexity or cost; preserve essential "
    "function, security, coverage, provenance, fail-closed behavior and independent recovery. Enforce in design, "
    "implementation, review and acceptance; exceptions require demonstrated necessity and explicit owner approval.",
    "Before expensive tests or publication, verify candidate phase (.hunter-preflight-mode), exact "
    "HEAD, canonical toolchain and mapped preventive selectors. Prefer scoped local checks and reuse "
    "authorized exact-HEAD proof.",
    "The tests-first-red phase proves only declared RED, never completion evidence. After fixing, "
    "remove the committed .hunter-preflight-mode marker via the governed transition to normal "
    "targeted local checks and authoritative hosted full proof.",
    "The full local suite requires a mandatory contract or documented evidence of necessity. Never "
    "bypass gates, retry unchanged failures or restart an already-running suite. Preserve checkpoints "
    "and aggregate independent failures before root correction; continue safe independent work. "
    "Incomplete review or validation is never final PASS.",
    "Before expanding scope_allowed_paths, record concrete evidence of insufficiency, exact added "
    "scope and expected cost.",
    "For governance maintenance, prove independent recovery with the component under repair unavailable; "
    "Use native GitHub protections first and retain Hunter-specific controls only for documented uncovered "
    "needs, with demonstrable security value, proportionate operational cost, and independent recovery. "
    "Remove or combine redundant controls only after equivalent protection is verified. "
    "The recovery contract does not authorize live action or candidate self-approval. "
    "Keep unproven recovery blocked without blocking unrelated authorized offline product work.",
    "Acceptance criteria and mission scope are immutable to the agent. Never omit, defer, reinterpret "
    "or narrow a criterion.",
    "An agent claim, report, local preflight, push or PR does not itself complete a mission. Only "
    "independent Hunter checks on current exact HEAD decide completion, including Readiness "
    "evaluate()/evaluate_completion_claim() and Issue acceptance coverage in "
    "hunter_pre_ready_review.py.",
)

CANONICAL_DEFECT_LIFECYCLES = frozenset(
    {"recorded", "regression-tested", "locally-enforced", "hosted-enforced", "merge-enforced", "prevented"}
)
CANONICAL_PREVENTION_BOUNDARIES = frozenset({"review", "local-pre-push", "hosted-gate", "merge-gate"})
#: Rank used only to break ties when bounded selection must prefer one
#: representative over another (dedup, and drop/downgrade ordering); it never
#: decides applicability, which stays a pure structural path match.
_LIFECYCLE_RANK = {
    stage: index
    for index, stage in enumerate(
        ("recorded", "regression-tested", "locally-enforced", "hosted-enforced", "merge-enforced", "prevented")
    )
}

#: Legacy array/detail preference for implicit direct semantic lineage and
#: inspection. Preserve prior canonical bytes whenever the mandatory floor
#: fits; only advisory detail is subject to this preference when knowledge
#: outgrows it. An explicit budget is always a hard limit. A real Smart
#: Prompt Machine compilation must supply its authenticated whole-prompt
#: budget and measurement; the direct representation cannot authorize it.
DEFAULT_PREVENTION_CONTEXT_MAX_BYTES = 12_000


class EngineeringContextAuthorityError(RuntimeError):
    """Raised when canonical engineering context cannot be proven safely."""

    def __init__(self, message: str, *, reason_code: str = "INVALID_ENGINEERING_CONTEXT_RECORD") -> None:
        super().__init__(message)
        self.reason_code = reason_code


class EngineeringContextBudgetError(EngineeringContextAuthorityError):
    """Measured budget overflow, distinct from context integrity failures."""

    def __init__(self, message: str, *, measured_bytes: int, budget_bytes: int) -> None:
        super().__init__(message, reason_code="PREVENTION_CONTEXT_BUDGET_EXCEEDED")
        self.measured_bytes = measured_bytes
        self.budget_bytes = budget_bytes


@dataclass(frozen=True)
class DependencyImpact:
    """Advisory closure; even a complete selection is never full-suite proof."""

    affected_paths: tuple[str, ...]
    unknown_paths: tuple[str, ...]
    indexed_files: int
    priority_paths: tuple[str, ...] = ()

    @property
    def full_required(self) -> bool:
        return bool(self.unknown_paths)


def _native_python_bindings(tree: ast.Module) -> set[str]:
    """Qualify canonical stdlib names only if no competing binding exists."""
    canonical = {
        alias.name
        for stmt in tree.body
        if isinstance(stmt, ast.Import)
        for alias in stmt.names
        if alias.asname is None and alias.name in {"sys", "subprocess"}
    }
    counts: dict[str, int] = defaultdict(int)
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            counts[node.asname or node.name.split(".", 1)[0]] += 1
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] += 1
        elif isinstance(node, ast.arg):
            counts[node.arg] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            counts[node.name] += 1
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                counts[name] += 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            counts[node.name] += 1
    return {name for name in canonical if counts[name] == 1}


def _literal_python_children(tree: ast.Module) -> tuple[tuple[str, ...], bool]:
    """Identify native Python -c invocations, not arbitrary string literals.

    They execute in a distinct interpreter scope, and their literal source is
    an actual dependency input. An unresolved script remains dynamic.
    """
    canonical = _native_python_bindings(tree)
    scripts: list[str] = []
    uncertain = False
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.Call)
            or not isinstance(node.func, ast.Attribute)
            or not isinstance(node.func.value, ast.Name)
            or node.func.value.id != "subprocess"
            or node.func.attr not in {"run", "call", "check_call", "check_output", "Popen"}
            or not node.args
            or not isinstance(node.args[0], (ast.List, ast.Tuple))
        ):
            continue
        argv = node.args[0].elts
        if len(argv) < 2 or not isinstance(argv[1], ast.Constant) or argv[1].value != "-c":
            continue
        executable = argv[0]
        if not (
            isinstance(executable, ast.Attribute)
            and isinstance(executable.value, ast.Name)
            and executable.value.id == "sys"
            and executable.attr == "executable"
        ):
            continue
        if (
            not {"subprocess", "sys"} <= canonical
            or len(argv) < 3
            or not isinstance(argv[2], ast.Constant)
            or not isinstance(argv[2].value, str)
            or any(k.arg is None or k.arg == "shell" and ast.unparse(k.value) != "False" for k in node.keywords)
        ):
            uncertain = True
            continue
        scripts.append(argv[2].value)
    return tuple(scripts), uncertain


@lru_cache(maxsize=2048)
def _python_references(
    source: str, source_path: str, *, include_children: bool = True
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[int, str], ...], bool, tuple[str, ...]]:
    """Parse inert text only. Cache syntax facts by content, never test results."""
    tree = ast.parse(source)
    imports: set[str] = set()
    literals: set[str] = set()
    relative: set[tuple[int, str]] = set()
    dynamic = False
    fixed_loads: set[str] = set()
    # Discharge only module-initialization loaders whose path/name are
    # syntactically fixed. Other call sites remain explicitly uncertain.
    # No execution, repository-specific path list or guessed runtime target.
    stores: dict[str, int] = defaultdict(int)
    for value in ast.walk(tree):
        if isinstance(value, ast.Name) and isinstance(value.ctx, (ast.Store, ast.Del)):
            stores[value.id] += 1
        elif isinstance(value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stores[value.name] += 1
        elif isinstance(value, ast.arg):
            stores[value.arg] += 1
        elif isinstance(value, (ast.Import, ast.ImportFrom)):
            for alias in value.names:
                canonical_path = (
                    isinstance(value, ast.ImportFrom)
                    and value in tree.body
                    and value.level == 0
                    and value.module == "pathlib"
                    and alias.name == "Path"
                    and alias.asname is None
                )
                canonical_loader = (
                    isinstance(value, ast.Import)
                    and value in tree.body
                    and alias.name in {"importlib", "importlib.util"}
                    and alias.asname is None
                )
                if not canonical_path and not canonical_loader:
                    stores[alias.asname or alias.name.split(".", 1)[0]] += 1
        elif isinstance(value, (ast.Global, ast.Nonlocal)):
            for binding in value.names:
                stores[binding] += 1
        elif isinstance(value, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and value.name:
            stores[value.name] += 1
    path_imported = (
        any(
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module == "pathlib"
            and any(alias.name == "Path" and alias.asname is None for alias in stmt.names)
            for stmt in tree.body
        )
        and stores["Path"] == 0
    )
    importlib_imported = (
        any(
            isinstance(stmt, ast.Import)
            and any(alias.name == "importlib.util" and alias.asname is None for alias in stmt.names)
            for stmt in tree.body
        )
        and stores["importlib"] == 0
    )
    import_module_imported = (
        any(
            isinstance(stmt, ast.Import)
            and any(alias.name in {"importlib", "importlib.util"} and alias.asname is None for alias in stmt.names)
            for stmt in tree.body
        )
        and stores["importlib"] == 0
    )
    fixed_names: dict[str, Path | str] = {}
    top_level_loads: dict[int, str] = {}
    top_level_imports: dict[int, str] = {}

    def constant(expr: ast.AST) -> Path | str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name):
            return fixed_names.get(expr.id)
        if isinstance(expr, ast.Call) and path_imported and isinstance(expr.func, ast.Name) and expr.func.id == "Path":
            if len(expr.args) != 1 or expr.keywords:
                return None
            arg = expr.args[0]
            if isinstance(arg, ast.Name) and arg.id == "__file__" and stores["__file__"] == 0:
                return Path(source_path)
            value = constant(arg)
            # Native test collection/execution has a fixed repository cwd.
            if isinstance(value, str) and source_path.startswith("tests/"):
                return Path(value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "resolve":
            if not expr.args and not expr.keywords:
                value = constant(expr.func.value)
                if isinstance(value, Path):
                    return value
        if isinstance(expr, ast.Attribute) and expr.attr == "parent":
            value = constant(expr.value)
            if isinstance(value, Path):
                return value.parent
        if (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr == "parents"
            and isinstance(expr.slice, ast.Constant)
            and isinstance(expr.slice.value, int)
            and not isinstance(expr.slice.value, bool)
        ):
            value = constant(expr.value.value)
            if isinstance(value, Path) and 0 <= expr.slice.value < len(value.parents):
                return value.parents[expr.slice.value]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            base, part = constant(expr.left), constant(expr.right)
            if isinstance(base, Path) and isinstance(part, str):
                candidate = base / part
                if not candidate.is_absolute() and ".." not in candidate.parts:
                    return candidate
        return None

    for stmt in tree.body:
        expr = stmt.value if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr)) else None
        if (
            isinstance(expr, ast.Call)
            and importlib_imported
            and ast.unparse(expr.func) == "importlib.util.spec_from_file_location"
        ):
            if len(expr.args) == 2 and not expr.keywords:
                name, target = constant(expr.args[0]), constant(expr.args[1])
                if isinstance(name, str) and isinstance(target, (Path, str)):
                    path = Path(target)
                    if not path.is_absolute() and ".." not in path.parts and path.suffix == ".py":
                        top_level_loads[id(expr)] = path.as_posix()
        if (
            isinstance(expr, ast.Call)
            and import_module_imported
            and ast.unparse(expr.func) == "importlib.import_module"
            and len(expr.args) == 1
            and not expr.keywords
        ):
            target = constant(expr.args[0])
            if isinstance(target, str) and all(part.isidentifier() for part in target.split(".")):
                top_level_imports[id(expr)] = target
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            if stores[name] == 1:
                value = constant(stmt.value)
                if value is not None:
                    fixed_names[name] = value
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = (module, *(f"{module}.{alias.name}".strip(".") for alias in node.names))
            if node.level:
                relative.update((node.level, name) for name in names if name)
            else:
                imports.update(name for name in names if name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A bounded literal is often the path to a workflow, fixture, data
            # or child script. Nothing from this scan is executed.
            if 0 < len(node.value) <= 512 and "\n" not in node.value:
                literals.add(node.value)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in {"import_module", "__import__", "spec_from_file_location", "run_path"}:
                if id(node) in top_level_loads:
                    fixed_loads.add(top_level_loads[id(node)])
                elif id(node) in top_level_imports:
                    imports.add(top_level_imports[id(node)])
                elif not node.args or not all(isinstance(arg, ast.Constant) for arg in node.args):
                    dynamic = True
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    imports.add(node.args[0].value)
    if include_children:
        children, unresolved = _literal_python_children(tree)
        dynamic = dynamic or unresolved
        for child in children:
            try:
                child_imports, child_literals, child_relative, child_dynamic, child_fixed = _python_references(
                    child, source_path
                )
            except (SyntaxError, ValueError, RecursionError):
                dynamic = True
                continue
            imports.update(child_imports)
            literals.update(child_literals)
            # -c has no package or source-file identity for such loaders.
            dynamic = dynamic or child_dynamic or bool(child_relative or child_fixed)
    return tuple(sorted(imports)), tuple(sorted(literals)), tuple(sorted(relative)), dynamic, tuple(sorted(fixed_loads))


def _location_initializer(value: ast.AST, *, path_constructor: bool, locations: set[str]) -> frozenset[int] | None:
    """A fixed module location describes a path, not its file contents."""
    if isinstance(value, ast.Name) and value.id in locations:
        return frozenset()
    if (
        path_constructor
        and isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "Path"
        and len(value.args) == 1
        and not value.keywords
    ):
        arg = value.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return frozenset()
        if isinstance(arg, ast.Name) and arg.id == "__file__":
            return frozenset({id(arg)})
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "resolve":
        if not value.args and not value.keywords:
            return _location_initializer(value.func.value, path_constructor=path_constructor, locations=locations)
    if isinstance(value, ast.Attribute) and value.attr == "parent":
        return _location_initializer(value.value, path_constructor=path_constructor, locations=locations)
    if (
        isinstance(value, ast.Subscript)
        and isinstance(value.value, ast.Attribute)
        and value.value.attr == "parents"
        and isinstance(value.slice, ast.Constant)
        and type(value.slice.value) is int
        and value.slice.value >= 0
    ):
        return _location_initializer(value.value.value, path_constructor=path_constructor, locations=locations)
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div) and isinstance(value.right, ast.Constant):
        if isinstance(value.right.value, str):
            return _location_initializer(value.left, path_constructor=path_constructor, locations=locations)
    if isinstance(value, ast.IfExp):
        check = value.test
        if (
            isinstance(check, ast.Compare)
            and isinstance(check.left, ast.Constant)
            and check.left.value == "__file__"
            and len(check.ops) == 1
            and isinstance(check.ops[0], ast.In)
            and len(check.comparators) == 1
            and isinstance(check.comparators[0], ast.Call)
            and isinstance(check.comparators[0].func, ast.Name)
            and check.comparators[0].func.id == "globals"
            and not check.comparators[0].args
            and not check.comparators[0].keywords
        ):
            left = _location_initializer(value.body, path_constructor=path_constructor, locations=locations)
            right = _location_initializer(value.orelse, path_constructor=path_constructor, locations=locations)
            if left is not None and right is not None:
                return left | right | {id(check.comparators[0].func)}
    return None


def _identifier_environment(tree: ast.Module) -> tuple[bool, frozenset[str], frozenset[int], bool]:
    """Resolve only closed, non-executable path and container declarations."""
    rebound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}
    rebound.update(n.arg for n in ast.walk(tree) if isinstance(n, ast.arg))
    rebound.update(
        n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )
    canonical_path = (
        any(
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module == "pathlib"
            and any(a.name == "Path" and a.asname is None for a in stmt.names)
            for stmt in tree.body
        )
        and not {"Path", "__file__", "globals"} & rebound
    )
    aliases = [a.asname or a.name.split(".")[0] for a in ast.walk(tree) if isinstance(a, ast.alias)]
    canonical_path = canonical_path and aliases.count("Path") == 1 and "globals" not in aliases
    locations: set[str] = set()
    allowed: set[int] = set()
    stores: dict[str, int] = defaultdict(int)
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            stores[n.id] += 1
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
            if stores[target] != 1 or target in aliases:
                continue
            proof = _location_initializer(stmt.value, path_constructor=canonical_path, locations=locations)
            if proof is not None:
                locations.add(target)
                allowed.update(proof)
    return canonical_path, frozenset(locations), frozenset(allowed), "frozenset" not in rebound | set(aliases)


def _identifier_parent(
    node: ast.AST, parents: Mapping[ast.AST, ast.AST], environment: tuple[bool, frozenset[str], frozenset[int], bool]
) -> ast.AST | None:
    """Follow only pure path/container construction to its actual use."""
    path_constructor, locations, _, frozen_set = environment
    parent = parents.get(node)
    while parent is not None:
        if isinstance(parent, (ast.List, ast.Tuple, ast.Set)):
            node, parent = parent, parents.get(parent)
        elif (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and (parent.func.id == "Path" and path_constructor or parent.func.id == "frozenset" and frozen_set)
            and parent.args == [node]
            and not parent.keywords
        ):
            node, parent = parent, parents.get(parent)
        elif (
            isinstance(parent, ast.BinOp)
            and isinstance(parent.op, ast.Div)
            and parent.right is node
            and _location_initializer(parent.left, path_constructor=path_constructor, locations=set(locations))
            is not None
        ):
            node, parent = parent, parents.get(parent)
        else:
            return parent
    return None


def _qualified_fixed_loader(tree: ast.Module, path: str) -> tuple[frozenset[int], str | None]:
    """Reuse the canonical exact fixed loader proof for native collection."""
    _, _, _, dynamic, fixed = _python_references(ast.unparse(tree), path)
    if dynamic or len(fixed) != 1:
        return frozenset(), None
    assignments = {
        stmt.targets[0].id: stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
    }
    spec_rows = [
        (name, stmt)
        for name, stmt in assignments.items()
        if isinstance(stmt.value, ast.Call) and ast.unparse(stmt.value.func) == "importlib.util.spec_from_file_location"
    ]
    if len(spec_rows) != 1:
        return frozenset(), None
    spec, spec_stmt = spec_rows[0]
    modules = [
        (name, stmt)
        for name, stmt in assignments.items()
        if isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == "importlib.util.module_from_spec"
        and len(stmt.value.args) == 1
        and ast.unparse(stmt.value.args[0]) == spec
        and not stmt.value.keywords
    ]
    if len(modules) != 1:
        return frozenset(), None
    module, module_stmt = modules[0]
    calls = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and ast.unparse(stmt.value.func) == f"{spec}.loader.exec_module"
        and len(stmt.value.args) == 1
        and ast.unparse(stmt.value.args[0]) == module
        and not stmt.value.keywords
    ]
    if len(calls) != 1:
        return frozenset(), None
    for name in (spec, module):
        if sum(
            isinstance(n, ast.Name)
            and n.id == name
            and isinstance(n.ctx, (ast.Store, ast.Del))
            or isinstance(n, ast.arg)
            and n.arg == name
            or isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name == name
            or isinstance(n, ast.alias)
            and (n.asname or n.name.split(".")[0]) == name
            for n in ast.walk(tree)
        ) != 1 or any(isinstance(n, (ast.Global, ast.Nonlocal)) and name in n.names for n in ast.walk(tree)):
            return frozenset(), None
    allowed_importlib = {id(n) for stmt in (spec_stmt, module_stmt) for n in ast.walk(stmt)}
    if any(isinstance(n, ast.Name) and n.id == "importlib" and id(n) not in allowed_importlib for n in ast.walk(tree)):
        return frozenset(), None
    imports = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Import)
        and len(stmt.names) == 1
        and stmt.names[0].name == "importlib.util"
        and stmt.names[0].asname is None
    ]
    if len(imports) != 1:
        return frozenset(), None
    _, _, location_nodes, _ = _identifier_environment(tree)
    # Only location declarations that feed this exact fixed spec are allowed.
    pending = [spec_stmt.value.args[1]]
    seen: set[str] = set()
    allowed_location: set[int] = set()
    while pending:
        expression = pending.pop()
        allowed_location.update(id(n) for n in ast.walk(expression) if id(n) in location_nodes)
        for n in ast.walk(expression):
            if isinstance(n, ast.Name) and n.id in assignments and n.id not in seen:
                seen.add(n.id)
                pending.append(assignments[n.id].value)
    return frozenset({id(imports[0]), *allowed_location}), module


def _identifier_binding_aliases(
    scope: ast.AST,
    name: str,
    parents: Mapping[ast.AST, ast.AST],
    declaration: ast.AST,
    environment: tuple[bool, frozenset[str], frozenset[int], bool],
) -> frozenset[str] | None:
    """A closed name and its aliases are identifiers, never file payload."""
    known: dict[str, ast.AST] = {name: declaration}
    scanned: set[str] = set()
    nodes = tuple(ast.walk(scope))
    while known.keys() - scanned:
        current = next(iter(known.keys() - scanned))
        scanned.add(current)
        origin = known[current]
        for node in nodes:
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id in {"eval", "exec", "globals", "locals", "vars"}
                and id(node) not in environment[2]
                or isinstance(node, ast.Attribute)
                and node.attr in {"__dict__", "__globals__"}
            ):
                return None
            if isinstance(node, ast.Name) and node.id == current:
                if node is origin:
                    continue
                if not isinstance(node.ctx, ast.Load):
                    return None
                parent = _identifier_parent(node, parents, environment)
                if isinstance(parent, ast.Compare):
                    continue
                if not isinstance(parent, (ast.Assign, ast.AnnAssign)) or parents.get(parent) is not scope:
                    return None
                targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                    return None
                target = targets[0]
                if target.id in known and known[target.id] is not target:
                    return None
                known[target.id] = target
            elif isinstance(node, ast.arg) and node.arg == current:
                return None
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == current:
                return None
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and current in node.names:
                return None
            elif isinstance(node, ast.alias) and (node.asname or node.name.split(".", 1)[0]) == current:
                if node is not origin:
                    return None
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == current:
                return None
            elif isinstance(node, ast.Constant) and node.value == current:
                return None
    return frozenset(known)


def _identifier_binding_only(
    scope: ast.AST, name: str, parents: Mapping[ast.AST, ast.AST], declaration: ast.AST
) -> bool:
    root = scope
    while root in parents:
        root = parents[root]
    if not isinstance(root, ast.Module):
        return False
    return _identifier_binding_aliases(scope, name, parents, declaration, _identifier_environment(root)) is not None


def _fixed_disjoint_reader(
    receiver: ast.AST | None,
    tree: ast.Module,
    path: str,
    parents: Mapping[ast.AST, ast.AST],
    environment: tuple[bool, frozenset[str], frozenset[int], bool],
) -> bool:
    """Prove a different fixed file identity, not merely a different variable name."""

    def scope_of(node: ast.AST) -> ast.AST:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                return node
        return tree

    seen: set[str] = set()
    scope = scope_of(receiver) if receiver is not None else tree

    def resolve(node: ast.AST | None) -> tuple[str, ...] | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (node.value,)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path" and environment[0]:
            return resolve(node.args[0]) if len(node.args) == 1 and not node.keywords else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            # Only a proven native Path base can give a fixed file identity.
            # An arbitrary receiver can overload division and is not proof.
            if _location_initializer(node.left, path_constructor=environment[0], locations=set(environment[1])) is None:
                return None
            return resolve(node.right)
        if isinstance(node, ast.Name) and node.id not in seen:
            seen.add(node.id)
            stores = [
                n
                for n in ast.walk(scope)
                if isinstance(n, ast.Name) and n.id == node.id and isinstance(n.ctx, (ast.Store, ast.Del))
            ]
            if len(stores) != 1:
                return None
            declaration = parents.get(stores[0])
            if isinstance(declaration, (ast.Assign, ast.AnnAssign)):
                return resolve(declaration.value)
            if isinstance(declaration, ast.For) and isinstance(declaration.iter, (ast.Tuple, ast.List)):
                values = tuple(
                    n.value for n in declaration.iter.elts if isinstance(n, ast.Constant) and isinstance(n.value, str)
                )
                if len(values) == len(declaration.iter.elts):
                    return values
        return None

    values = resolve(receiver)
    return bool(values) and all(
        value
        and not Path(value).is_absolute()
        and ".." not in Path(value).parts
        and Path(value).name != Path(path).name
        for value in (values or ())
    )


def _identifier_path_bindings(
    tree: ast.Module,
    path: str,
    *,
    parents: Mapping[ast.AST, ast.AST] | None = None,
    environment: tuple[bool, frozenset[str], frozenset[int], bool] | None = None,
) -> frozenset[str] | None:
    """Classify a literal path edge as identifier-only, or possibly file data."""
    if parents is None:
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    if environment is None:
        environment = _identifier_environment(tree)
    if any(
        isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in {"eval", "exec", "globals", "locals", "vars"}
        and id(node) not in environment[2]
        or isinstance(node, ast.Attribute)
        and node.attr in {"__dict__", "__globals__"}
        for node in ast.walk(tree)
    ):
        return None
    # A comparison does not discharge an independent opaque file reader in
    # the same retained source. Without a fixed disjoint file input, the
    # literal could identify that reader's real payload.
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        receiver: ast.AST | None = None
        if isinstance(call.func, ast.Name) and call.func.id == "open":
            if call.args:
                receiver = call.args[0]
        elif isinstance(call.func, ast.Attribute) and call.func.attr in {"open", "read_text", "read_bytes"}:
            if isinstance(call.func.value, ast.Name) and call.func.value.id in {"os", "io"} and call.args:
                receiver = call.args[0]
            else:
                receiver = call.func.value
        else:
            continue
        if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "Path":
            receiver = receiver.args[0] if len(receiver.args) == 1 and not receiver.keywords else None
        if not isinstance(receiver, ast.Constant) or not isinstance(receiver.value, str):
            if not _fixed_disjoint_reader(receiver, tree, path, parents, environment):
                return None
    exported: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node.value not in {path, Path(path).name, "./" + path}:
            continue
        parent = _identifier_parent(node, parents, environment)
        if isinstance(parent, ast.Compare):
            continue
        if not isinstance(parent, (ast.Assign, ast.AnnAssign)):
            return None
        scope = parents.get(parent)
        if not isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)) or parent not in scope.body:
            return None
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            return None
        target = targets[0]
        aliases = _identifier_binding_aliases(scope, target.id, parents, target, environment)
        if aliases is None:
            return None
        if isinstance(scope, ast.Module):
            exported.update(aliases)
    return frozenset(exported)


def _tracked_dependency_paths(root: Path) -> tuple[str, ...]:
    # Hooks can carry a different GIT_DIR/index. Do not bind a read-only
    # dependency index to that ambient repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    raw = subprocess.check_output(("git", "ls-files", "-z"), cwd=root, env=env, stderr=subprocess.DEVNULL)
    return tuple(os.fsdecode(path) for path in raw.split(b"\0") if path)


@dataclass(frozen=True)
class _DependencySnapshot:
    """Exact immutable graph inputs, not a cached decision or test result."""

    root: Path
    revision: str
    paths: tuple[str, ...]
    sources: tuple[tuple[str, str | None], ...]
    inventory_error: str = ""
    revision_required: bool = True


def _dependency_revision(root: Path) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        revision = subprocess.check_output(
            ("git", "rev-parse", "--verify", "HEAD^{commit}"),
            cwd=root,
            env=env,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return revision if len(revision) == 40 and all(c in "0123456789abcdef" for c in revision) else ""


def _open_dependency_source(path: str, flags: int) -> int:
    # Reject a symlink introduced between parent resolution and opening the
    # leaf. Nonblocking open also avoids hanging on a replaced special file.
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read_dependency_source(root: Path, name: str, parents: dict[str, str | None]) -> str | None:
    parent, leaf = os.path.split(name)
    try:
        # Resolve and check containment once per directory per independent
        # scan, not once per file. Never cache file bytes or directory identity
        # across scans.
        if parent not in parents:
            resolved = (root / parent).resolve()
            parents[parent] = os.fspath(resolved) if resolved.is_relative_to(root) else None
        directory = parents[parent]
        if directory is None:
            return None
        with open(os.path.join(directory, leaf), "rb", opener=_open_dependency_source) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 2_000_000:
                return None
            # Allocate for the ordinary exact file size, not the maximum
            # bound for each of the thousands of small tracked sources.
            # If it grew after fstat, still read every byte up to the
            # original hard limit, never compare a truncated prefix.
            raw = source.read(info.st_size + 1)
            if len(raw) > info.st_size:
                raw += source.read(2_000_001 - len(raw))
        if len(raw) > 2_000_000:
            return None
        return raw.decode("utf-8")
    except (OSError, UnicodeError, ValueError):
        return None


def _capture_dependency_snapshot(root: Path, tracked_paths: Sequence[str] | None = None) -> _DependencySnapshot:
    root = root.resolve()
    try:
        paths = tuple(sorted(set(tracked_paths if tracked_paths is not None else _tracked_dependency_paths(root))))
    except (OSError, subprocess.SubprocessError):
        return _DependencySnapshot(root, "", (), (), "tracked dependency inventory unavailable")
    if not paths:
        return _DependencySnapshot(root, "", (), (), "empty dependency inventory")
    revision = _dependency_revision(root) if tracked_paths is None else ""
    sources: list[tuple[str, str | None]] = []
    parents: dict[str, str | None] = {}
    for name in paths:
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != name:
            continue
        if relative.suffix != ".py" or not name.startswith(("src/", "scripts/", "tests/")):
            continue
        sources.append((name, _read_dependency_source(root, name, parents)))
    if tracked_paths is None and _dependency_revision(root) != revision:
        return _DependencySnapshot(root, "", paths, (), "dependency HEAD changed during snapshot capture")
    return _DependencySnapshot(root, revision, paths, tuple(sources), revision_required=tracked_paths is None)


def _snapshot_matches(snapshot: _DependencySnapshot) -> bool:
    """Check exact current bytes without rebuilding or retaining another snapshot.

    Both prompt compilation and the independent dispatch digest call this
    boundary. File metadata or an unchanged HEAD alone is not evidence.
    """
    if snapshot.inventory_error:
        return _capture_dependency_snapshot(snapshot.root) == snapshot
    if not snapshot.revision or _dependency_revision(snapshot.root) != snapshot.revision:
        return False
    try:
        if tuple(sorted(set(_tracked_dependency_paths(snapshot.root)))) != snapshot.paths:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    parents: dict[str, str | None] = {}
    for name, expected in snapshot.sources:
        if _read_dependency_source(snapshot.root, name, parents) != expected:
            return False
    return _dependency_revision(snapshot.root) == snapshot.revision


@dataclass(frozen=True)
class _DependencyGraph:
    safe_paths: frozenset[str]
    reverse: Mapping[str, tuple[str, ...]]
    uncertain: frozenset[str]
    unreadable: frozenset[str]
    indexed: int
    modules: Mapping[str, set[str]]
    basenames: Mapping[str, set[str]]
    facades: Mapping[str, Mapping[str, str]]
    facade_requests: Mapping[str, Mapping[str, frozenset[str] | None]]
    identifier_roles: Mapping[str, Mapping[str, frozenset[str]]]


_graph_lock = RLock()


def _dependency_targets(
    module: str, consumer: str, modules: Mapping[str, set[str]], safe_paths: set[str] | frozenset[str]
) -> set[str]:
    # A dotted import may name a member rather than a module. Native
    # pytest's prepend mode also resolves bare test helper imports from
    # the consumer's own directory, not arbitrary matching basenames.
    coordinates = (module, module.rsplit(".", 1)[0]) if "." in module else (module,)
    matches = set(modules.get(coordinates[0], ()))
    if not matches and len(coordinates) > 1:
        matches.update(modules.get(coordinates[1], ()))
    if consumer.startswith("tests/"):
        directory = Path(consumer).parent
        for coordinate in coordinates:
            relative = coordinate.replace(".", "/")
            local = (directory / (relative + ".py")).as_posix()
            package = (directory / relative / "__init__.py").as_posix()
            for candidate in (local, package):
                if candidate in safe_paths:
                    matches.add(candidate)
            if local in safe_paths or package in safe_paths:
                break
    return matches


def _dependency_source_inputs(
    name: str,
    imports: Sequence[str],
    literals: Sequence[str],
    relative: Sequence[tuple[int, str]],
    fixed_loads: Sequence[str],
    modules: Mapping[str, set[str]],
    basenames: Mapping[str, set[str]],
    safe_paths: set[str] | frozenset[str],
    source: str,
    roles: dict[str, frozenset[str]] | None = None,
) -> set[str]:
    """Use the same canonical edge rules for whole and projected source."""
    deps: set[str] = set()
    for module in imports:
        deps.update(_dependency_targets(module, name, modules, safe_paths))
    module_parts = name.removeprefix("src/").removesuffix(".py").split("/")[:-1]
    for level, relative_module in relative:
        if level <= len(module_parts) + 1:
            prefix = module_parts[: len(module_parts) - level + 1]
            deps.update(_dependency_targets(".".join((*prefix, relative_module)), name, modules, safe_paths))
    deps.update(set(fixed_loads) & safe_paths)
    literal_targets: set[str] = set()
    for literal in literals:
        # Exact paths and unique leaf names cover runpy/importlib,
        # subprocess fixtures and Path(...)/"filename" without guessing.
        value = literal.removeprefix("./")
        if value in safe_paths:
            literal_targets.add(value)
        elif value in basenames and len(basenames[value]) == 1:
            literal_targets.update(basenames[value])
    # A content consumer, including an actual import or loader, wins over
    # a path declaration. Separate only proved identifier relations.
    candidate_paths = literal_targets - deps
    if candidate_paths:
        tree = ast.parse(source)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        environment = _identifier_environment(tree)
        present = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        children, unresolved = _literal_python_children(tree)
        child_literals = set()
        for child in children:
            try:
                child_literals.update(_python_references(child, name)[1])
            except (ValueError, SyntaxError, RecursionError):
                unresolved = True
        for target in candidate_paths:
            coordinates = {target, Path(target).name, "./" + target}
            bindings = (
                _identifier_path_bindings(tree, target, parents=parents, environment=environment)
                if coordinates & present and not unresolved and not coordinates & child_literals
                else None
            )
            if bindings is None:
                deps.add(target)
                continue
            if roles is not None:
                roles[target] = bindings
            # Exported names may be consumed by other modules. Retain the
            # possible payload until the exact package resolves those uses.
            if bindings:
                deps.add(target)
    if name.startswith("tests/"):
        for parent in Path(name).parents:
            fixture = (parent / "conftest.py").as_posix()
            if fixture in safe_paths:
                deps.add(fixture)
    return deps - {name}


def _module_surface_requests(
    tree: ast.Module, consumer: str, graph: _DependencyGraph, *, child_scope: bool = False
) -> dict[str, frozenset[str]]:
    """One pass over retained source: exact symbol imports, not whole files.

    A missing entry means full input. Escapes, ambiguous bindings, implicit
    initializers, literal/reflective selectors and mutation stay fail-closed.
    """
    nodes = tuple(ast.walk(tree))
    parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    bindings: dict[str, tuple[str, str | None, ast.alias]] = {}
    local_scopes: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    rejected: set[str] = set()
    symbols: dict[str, set[str]] = {}
    parts = consumer.removeprefix("src/").removesuffix(".py").split("/")[:-1]

    def targets(name: str) -> set[str]:
        return _dependency_targets(name, consumer, graph.modules, graph.safe_paths)

    def import_scope(node: ast.AST) -> tuple[bool, ast.FunctionDef | ast.AsyncFunctionDef | None]:
        if node in tree.body:
            return True, None
        child = node
        parent = parents.get(child)
        # A try body is in the same lexical scope; the actual guarded import
        # and its exception behavior remain in the signed retained source.
        while isinstance(parent, ast.Try) and child in parent.body:
            child, parent = parent, parents.get(parent)
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and child in parent.body:
            return True, parent
        # Other branch-local, class, exception-handler and reflective imports
        # are not a positively qualified lexical binding.
        return False, None

    def inside_local_body(node: ast.AST, scope: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        child = node
        while (parent := parents.get(child)) is not None:
            if parent is scope:
                return child in scope.body
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return False
            child = parent
        return False

    def bind(
        target: str, member: str | None, alias: ast.alias, scope: ast.FunctionDef | ast.AsyncFunctionDef | None
    ) -> None:
        if not target.endswith(".py") or target.endswith("/__init__.py"):
            return
        name = alias.asname or alias.name.split(".", 1)[0]
        if name in bindings:
            rejected.update((target, bindings[name][0]))
            return
        bindings[name] = (target, member, alias)
        if scope is not None:
            local_scopes[name] = scope
        symbols.setdefault(target, set())

    for node in nodes:
        if isinstance(node, ast.Import):
            qualified, scope = import_scope(node)
            for alias in node.names:
                matches = targets(alias.name)
                if len(matches) != 1 or not qualified or ("." in alias.name and not alias.asname):
                    rejected.update(matches)
                else:
                    bind(next(iter(matches)), None, alias, scope)
        elif isinstance(node, ast.ImportFrom):
            qualified, scope = import_scope(node)
            module = node.module or ""
            if node.level:
                if node.level > len(parts) + 1:
                    return {}
                module = ".".join((*parts[: len(parts) - node.level + 1], module)).strip(".")
            base = targets(module)
            for alias in node.names:
                member = targets(f"{module}.{alias.name}".strip("."))
                if not qualified or alias.name == "*":
                    rejected.update(base | member)
                elif base == member and len(base) == 1:
                    bind(next(iter(base)), alias.name, alias, scope)
                elif len(member - base) == 1:
                    # An actual submodule import still initializes its parent.
                    rejected.update(base)
                    bind(next(iter(member - base)), None, alias, scope)
                else:
                    rejected.update(base | member)

    literal_targets: dict[str, set[str]] = defaultdict(set)
    for name, (target, _, _) in bindings.items():
        literal_targets[name].add(target)
        literal_targets[target].add(target)
        literal_targets["./" + target].add(target)
        literal_targets[Path(target).name].add(target)
        literal_targets[target.removesuffix(".py").replace("/", ".")].add(target)
        literal_targets[target.removeprefix("src/").removeprefix("scripts/").removesuffix(".py").replace("/", ".")].add(
            target
        )

    for node in nodes:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id in {"eval", "exec", "globals", "locals", "vars"}:
                return {}
            binding = bindings.get(node.id)
            if binding is None:
                continue
            target, member, _ = binding
            if not isinstance(node.ctx, ast.Load) or (
                (scope := local_scopes.get(node.id)) is not None and not inside_local_body(node, scope)
            ):
                rejected.add(target)
            elif member is not None:
                symbols[target].add(member)
            else:
                parent = parents.get(node)
                if (
                    not isinstance(parent, ast.Attribute)
                    or parent.value is not node
                    or not isinstance(parent.ctx, ast.Load)
                    or parent.attr.startswith("__")
                ):
                    rejected.add(target)
                else:
                    symbols[target].add(parent.attr)
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
        ):
            if node.name in bindings:
                rejected.add(bindings[node.name][0])
        elif isinstance(node, ast.arg) and node.arg in bindings:
            rejected.add(bindings[node.arg][0])
        elif isinstance(node, ast.alias):
            name = node.asname or node.name.split(".", 1)[0]
            if name in bindings and node is not bindings[name][2]:
                rejected.add(bindings[name][0])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            rejected.update(bindings[name][0] for name in node.names if name in bindings)
        elif isinstance(node, ast.Attribute) and node.attr in {"__dict__", "__globals__", "modules"}:
            module_slot = parents.get(node)
            assignment = parents.get(module_slot) if module_slot is not None else None
            if not (
                child_scope
                and "sys" in _native_python_bindings(tree)
                and node.attr == "modules"
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
                and isinstance(module_slot, ast.Subscript)
                and isinstance(module_slot.ctx, ast.Store)
                and isinstance(module_slot.slice, ast.Constant)
                and isinstance(module_slot.slice.value, str)
                and isinstance(assignment, ast.Assign)
                and assignment in tree.body
                and assignment.targets == [module_slot]
                and isinstance(assignment.value, ast.Constant)
                and assignment.value.value is None
            ):
                return {}
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            rejected.update(literal_targets.get(node.value, ()))
            # Dotted string patch targets are not proof of a closed direct
            # attribute access. A full test may use monkeypatch/setattr.
            sections = node.value.split(".")
            for end in range(1, len(sections)):
                rejected.update(literal_targets.get(".".join(sections[:end]), ()))
    result = {target: frozenset(names) for target, names in symbols.items() if target not in rejected}
    scripts, unresolved = _literal_python_children(tree)
    if unresolved:
        return {}
    if not scripts:
        return result

    def direct_inputs(source: str) -> set[str]:
        imports, literals, relative, dynamic, fixed = _python_references(source, consumer, include_children=False)
        if dynamic:
            raise ValueError("unresolved invocation source")
        deps = _dependency_source_inputs(
            consumer, imports, literals, relative, fixed, graph.modules, graph.basenames, graph.safe_paths, source
        )
        requests = _facade_source_requests(consumer, source, deps, graph.facades, graph.modules, graph.safe_paths)
        deps.update(_facade_targets(requests, graph.facades, graph.modules, graph.safe_paths))
        return deps

    try:
        # A parent import and a child import are independent scopes. Raw
        # input from either scope is absorbing; only exact requests combine.
        seen = direct_inputs(ast.unparse(tree))
        for script in scripts:
            child_tree = ast.parse(script)
            child_inputs = direct_inputs(script)
            child_requests = _module_surface_requests(child_tree, consumer, graph, child_scope=True)
            for target in child_inputs:
                requested = child_requests.get(target)
                if requested is None or target in seen and target not in result:
                    result.pop(target, None)
                else:
                    result[target] = result.get(target, frozenset()) | requested
            seen.update(child_inputs)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    return result


def _lazy_export_contract(path: str, source: str) -> dict[str, str] | None:
    """Recognize a finite explicit package export contract, not dynamic Python.

    The normal shared graph remains conservative for every other initializer.
    Type-checking imports and dormant export branches are not import-time
    producer dependencies. Exact static export targets remain actual inputs.
    """
    if not path.endswith("/__init__.py"):
        return None
    try:
        tree = ast.parse(source)
        body = list(tree.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body.pop(0)
        if len(body) != 6:
            return None
        future, typing_import, type_block, all_decl, getter, directory = body
        if (
            ast.unparse(future) != "from __future__ import annotations"
            or not isinstance(typing_import, ast.ImportFrom)
            or typing_import.module != "typing"
            or typing_import.level
            or {(a.name, a.asname) for a in typing_import.names} != {("TYPE_CHECKING", None), ("Any", None)}
            or not isinstance(type_block, ast.If)
            or ast.unparse(type_block.test) != "TYPE_CHECKING"
            or type_block.orelse
            or not isinstance(all_decl, ast.Assign)
            or len(all_decl.targets) != 1
            or ast.unparse(all_decl.targets[0]) != "__all__"
            or not isinstance(getter, ast.FunctionDef)
            or getter.name != "__getattr__"
            or not isinstance(directory, ast.FunctionDef)
            or directory.name != "__dir__"
        ):
            return None
        exported = ast.literal_eval(all_decl.value)
        if (
            not isinstance(exported, list)
            or not all(isinstance(n, str) and n.isidentifier() for n in exported)
            or len(set(exported)) != len(exported)
        ):
            return None
        mapping: dict[str, str] = {}
        branches: list[str] = []
        for index, statement in enumerate(type_block.body):
            if (
                not isinstance(statement, ast.ImportFrom)
                or statement.level
                or not statement.module
                or not all(part.isidentifier() for part in statement.module.split("."))
            ):
                return None
            names = tuple(a.name for a in statement.names)
            if not names or any(
                a.asname is not None or not a.name.isidentifier() or a.name in mapping for a in statement.names
            ):
                return None
            mapping.update({name: statement.module for name in names})
            branches.append(
                f"    if name in {names!r}:\n        import {statement.module} as component_{index}\n        return getattr(component_{index}, name)\n"
            )
        if set(mapping) != set(exported):
            return None
        expected_getter = ast.parse(
            "def __getattr__(name: str) -> Any:\n"
            + "".join(branches)
            + '    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")\n'
        ).body[0]
        expected_dir = ast.parse(
            "def __dir__() -> list[str]:\n    return sorted(set(globals()) | set(__all__))\n"
        ).body[0]
        if ast.dump(getter, include_attributes=False) != ast.dump(
            expected_getter, include_attributes=False
        ) or ast.dump(directory, include_attributes=False) != ast.dump(expected_dir, include_attributes=False):
            return None
        return mapping
    except (SyntaxError, ValueError, TypeError):
        return None


def _facade_source_requests(
    name: str,
    source: str,
    deps: set[str],
    facades: Mapping[str, Mapping[str, str]],
    modules: Mapping[str, set[str]],
    safe_paths: set[str] | frozenset[str],
) -> dict[str, frozenset[str] | None]:
    """Resolve explicit export imports; opaque whole-module access retains all.

    Parent package initialization is a real contract, separate from requesting
    any export. Unknown attributes, star and dynamic whole-module access remain
    conservative. None means every export, not an empty dependency.
    """
    requests: dict[str, frozenset[str] | None] = {}

    def record(path: str, names: frozenset[str] | None) -> None:
        if path not in requests:
            requests[path] = names
        elif requests[path] is not None:
            requests[path] = None if names is None else requests[path] | names

    # An imported submodule executes a parent initializer, not every export.
    for dep in {name, *deps}:
        if dep.startswith("src/"):
            for parent in Path(dep).parents:
                facade = (parent / "__init__.py").as_posix()
                if facade in facades and facade != name and facade != dep:
                    record(facade, frozenset())
    direct = set(deps) & facades.keys()
    facade_modules = {
        path.removeprefix("src/").removesuffix("/__init__.py").replace("/", "."): path for path in facades
    }
    if not direct and not requests and not any(module in source for module in facade_modules):
        return {}
    tree = ast.parse(source)
    observed: set[str] = set()
    literal_paths = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for facade in _dependency_targets(alias.name, name, modules, safe_paths) & facades.keys():
                    observed.add(facade)
                    record(facade, None)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                parts = name.removeprefix("src/").removesuffix(".py").split("/")[:-1]
                if node.level > len(parts) + 1:
                    continue
                module = ".".join((*parts[: len(parts) - node.level + 1], module)).strip(".")
            base = _dependency_targets(module, name, modules, safe_paths) & facades.keys()
            for facade in base:
                observed.add(facade)
                for alias in node.names:
                    if alias.name in facades[facade]:
                        record(facade, frozenset({alias.name}))
                    elif alias.name == "*" or not (
                        _dependency_targets(f"{module}.{alias.name}", name, modules, safe_paths) - {facade}
                    ):
                        record(facade, None)
                    else:
                        record(facade, frozenset())
            for alias in node.names:
                for facade in (
                    _dependency_targets(f"{module}.{alias.name}", name, modules, safe_paths) & facades.keys()
                ) - base:
                    observed.add(facade)
                    record(facade, None)

    def dotted(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            prefix = dotted(node.value)
            return f"{prefix}.{node.attr}" if prefix else ""
        return ""

    nested_attributes = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for node in ast.walk(tree):
        # Importing a dotted submodule also binds its root. Explicit later
        # access to a package export (or the package object itself) must not
        # be hidden by an initializer-only import.
        if isinstance(node, ast.Attribute) and id(node) not in nested_attributes:
            coordinate = dotted(node)
            for module, facade in facade_modules.items():
                if coordinate == module:
                    record(facade, None)
                elif coordinate.startswith(module + "."):
                    member = coordinate[len(module) + 1 :].split(".", 1)[0]
                    if member in facades[facade]:
                        record(facade, frozenset({member}))
                    elif not (_dependency_targets(f"{module}.{member}", name, modules, safe_paths) - {facade}):
                        record(facade, None)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr", "setattr", "delattr", "vars", "dir"}
            and node.args
        ):
            coordinate = dotted(node.args[0])
            for module, facade in facade_modules.items():
                if coordinate and (coordinate == module or module.startswith(coordinate + ".")):
                    record(facade, None)
    for module, facade in facade_modules.items():
        if (facade in direct and facade not in observed) or facade in literal_paths or module in literal_paths:
            record(facade, None)
    return requests


def _facade_targets(
    requests: Mapping[str, frozenset[str] | None],
    facades: Mapping[str, Mapping[str, str]],
    modules: Mapping[str, set[str]],
    safe_paths: frozenset[str] | set[str],
) -> set[str]:
    result: set[str] = set(requests)
    for path, names in requests.items():
        exports = facades[path]
        for name in exports if names is None else names:
            result.update(_dependency_targets(exports[name], path, modules, safe_paths))
    return result


@lru_cache(maxsize=4)
def _build_dependency_graph(snapshot: _DependencySnapshot) -> _DependencyGraph:
    """Parse and build once per exact content snapshot; never execute source."""
    paths = snapshot.paths
    modules: dict[str, set[str]] = defaultdict(set)
    basenames: dict[str, set[str]] = defaultdict(set)
    reverse: dict[str, set[str]] = defaultdict(set)
    uncertain: set[str] = set()
    unreadable: set[str] = set()
    safe_paths: set[str] = set()
    indexed = 0
    for name in sorted(paths):
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            unreadable.add(name)
            continue
        safe_paths.add(name)
        basenames[path.name].add(name)
        if path.suffix != ".py":
            continue
        aliases = {name[:-3].replace("/", ".").removesuffix(".__init__")}
        for prefix in ("src/", "scripts/"):
            if name.startswith(prefix):
                aliases.add(name[len(prefix) : -3].replace("/", ".").removesuffix(".__init__"))
        for alias in aliases:
            modules[alias].add(name)

    facades: dict[str, Mapping[str, str]] = {}
    for name, source in snapshot.sources:
        if (
            source is not None
            and (contract := _lazy_export_contract(name, source)) is not None
            and all(len(_dependency_targets(target, name, modules, safe_paths)) == 1 for target in contract.values())
        ):
            facades[name] = MappingProxyType(contract)
    requests_by_source: dict[str, Mapping[str, frozenset[str] | None]] = {}
    roles_by_source: dict[str, Mapping[str, frozenset[str]]] = {}

    for name, source in snapshot.sources:
        try:
            if source is None:
                raise ValueError("unindexable source")
            imports, literals, relative, dynamic, fixed_loads = _python_references(source, name)
        except (SyntaxError, ValueError):
            unreadable.add(name)
            continue
        indexed += 1
        roles: dict[str, frozenset[str]] = {}
        deps = (
            set()
            if name in facades
            else _dependency_source_inputs(
                name, imports, literals, relative, fixed_loads, modules, basenames, safe_paths, source, roles
            )
        )
        if roles:
            roles_by_source[name] = MappingProxyType(roles)
        requests = _facade_source_requests(name, source, deps, facades, modules, safe_paths)
        if requests:
            requests_by_source[name] = MappingProxyType(requests)
            deps.update(_facade_targets(requests, facades, modules, safe_paths))
        if dynamic or not set(fixed_loads) <= safe_paths:
            uncertain.add(name)
        for dep in deps - {name}:
            reverse[dep].add(name)

    return _DependencyGraph(
        frozenset(safe_paths),
        MappingProxyType({name: tuple(sorted(consumers)) for name, consumers in reverse.items()}),
        frozenset(uncertain),
        frozenset(unreadable),
        indexed,
        MappingProxyType(modules),
        MappingProxyType(basenames),
        MappingProxyType(facades),
        MappingProxyType(requests_by_source),
        MappingProxyType(roles_by_source),
    )


def _projected_dependency_inputs(
    graph: _DependencyGraph, path: str, source: str, *, roles: dict[str, frozenset[str]] | None = None
) -> tuple[frozenset[str], bool]:
    imports, literals, relative, dynamic, fixed_loads = _python_references(source, path)
    inputs = _dependency_source_inputs(
        path, imports, literals, relative, fixed_loads, graph.modules, graph.basenames, graph.safe_paths, source, roles
    )
    if path in graph.facades:
        inputs = set()
    requests = _facade_source_requests(path, source, inputs, graph.facades, graph.modules, graph.safe_paths)
    inputs.update(_facade_targets(requests, graph.facades, graph.modules, graph.safe_paths))
    return frozenset(inputs), dynamic or not set(fixed_loads) <= graph.safe_paths


def _retained_identifier_consumption(
    graph: _DependencyGraph,
    path: str,
    trees: Mapping[str, ast.Module],
    edges: Mapping[str, set[str]],
    roles: Mapping[str, Mapping[str, frozenset[str]]],
) -> bool:
    """Resolve the actual identifier uses in the retained execution scope.

    A real input, raw module escape, unknown import, or dynamic scope remains
    content-bound. Module aliases used only for *other* attributes do not
    turn a declared path value into a file read.
    """
    consumers = {owner for owner, inputs in edges.items() if path in inputs}
    if not consumers:
        return False
    pending: set[tuple[str, str]] = set()
    for owner in consumers:
        names = roles.get(owner, {}).get(path)
        if names is None:
            return False
        pending.update((owner, name) for name in names)
    reverse: dict[str, set[str]] = defaultdict(set)
    for consumer, inputs in edges.items():
        for producer in inputs:
            reverse[producer].add(consumer)
    seen: set[tuple[str, str]] = set()
    contexts: dict[str, tuple[dict[ast.AST, ast.AST], tuple[bool, frozenset[str], frozenset[int], bool]]] = {}
    while pending - seen:
        owner, binding = next(iter(pending - seen))
        seen.add((owner, binding))
        for consumer in reverse.get(owner, ()):
            if consumer == owner:
                continue
            tree = trees.get(consumer)
            if tree is None:
                return False
            if consumer not in contexts:
                contexts[consumer] = (
                    {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)},
                    _identifier_environment(tree),
                )
            parents, environment = contexts[consumer]
            module_aliases: set[str] = set()
            for statement in ast.walk(tree):
                if isinstance(statement, ast.Import):
                    for alias in statement.names:
                        if owner in _dependency_targets(alias.name, consumer, graph.modules, graph.safe_paths):
                            if "." in alias.name and alias.asname is None:
                                return False
                            module_aliases.add(alias.asname or alias.name)
                elif isinstance(statement, ast.ImportFrom):
                    module = statement.module or ""
                    if statement.level:
                        parts = consumer.removeprefix("src/").removesuffix(".py").split("/")[:-1]
                        if statement.level > len(parts) + 1:
                            return False
                        module = ".".join((*parts[: len(parts) - statement.level + 1], module)).strip(".")
                    base = _dependency_targets(module, consumer, graph.modules, graph.safe_paths)
                    for alias in statement.names:
                        member = _dependency_targets(
                            f"{module}.{alias.name}", consumer, graph.modules, graph.safe_paths
                        )
                        if owner in member - base:
                            module_aliases.add(alias.asname or alias.name)
                            continue
                        if owner not in base:
                            continue
                        if alias.name == "*":
                            return False
                        if alias.name != binding:
                            continue
                        if base != {owner}:
                            return False
                        scope = parents.get(statement)
                        if not isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
                            return False
                        name = alias.asname or binding
                        exported = _identifier_binding_aliases(scope, name, parents, alias, environment)
                        if exported is None:
                            return False
                        if isinstance(scope, ast.Module):
                            pending.update((consumer, value) for value in exported)
            for alias in module_aliases:
                if (
                    sum(
                        isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == alias for n in ast.walk(tree)
                    )
                    != 1
                ):
                    return False
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name) and node.id == alias:
                        attr = parents.get(node)
                        if (
                            not isinstance(node.ctx, ast.Load)
                            or not isinstance(attr, ast.Attribute)
                            or attr.value is not node
                        ):
                            return False
                        if attr.attr != binding:
                            continue
                        use = _identifier_parent(attr, parents, environment)
                        if isinstance(use, ast.Compare):
                            continue
                        if not isinstance(use, (ast.Assign, ast.AnnAssign)):
                            return False
                        scope = parents.get(use)
                        targets = use.targets if isinstance(use, ast.Assign) else [use.target]
                        if (
                            not isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))
                            or len(targets) != 1
                            or not isinstance(targets[0], ast.Name)
                        ):
                            return False
                        exported = _identifier_binding_aliases(scope, targets[0].id, parents, targets[0], environment)
                        if exported is None:
                            return False
                        if isinstance(scope, ast.Module):
                            pending.update((consumer, value) for value in exported)
                    elif isinstance(node, ast.arg) and node.arg == alias:
                        return False
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == alias:
                        return False
            # A literal child interpreter can access the exported symbol in
            # a different namespace. The normal child edge analysis must
            # retain it rather than claim comparison-only consumption here.
            scripts, unresolved = _literal_python_children(tree)
            if unresolved or any(binding in script for script in scripts):
                return False
    return True


def _prepared_graph(snapshot: _DependencySnapshot) -> _DependencyGraph:
    # lru_cache itself permits concurrent duplicate misses. Serialize cold
    # preparations, not independent scope queries.
    with _graph_lock:
        return _build_dependency_graph(snapshot)


@dataclass(frozen=True)
class _PreparedDependencySnapshot:
    snapshot: _DependencySnapshot
    graph: _DependencyGraph


# A live authority keeps its deployment snapshot alive even if unrelated DPM
# preparations evict the bounded graph cache. Request-scoped knowledge overlay
# authorities cannot silently re-base the active deployment on different files.
_live_snapshots: WeakValueDictionary[Path, _PreparedDependencySnapshot] = WeakValueDictionary()


def _prepare_authority_snapshot(root: Path) -> _PreparedDependencySnapshot:
    root = root.resolve()
    with _graph_lock:
        live = _live_snapshots.get(root)
        if live is not None:
            # Resolving new Knowledge for a request must not re-read all source
            # files before the actual compile. Pin the deployment revision now;
            # exact source bytes are independently checked at each compile.
            if live.snapshot.revision and _dependency_revision(root) != live.snapshot.revision:
                raise EngineeringContextAuthorityError(
                    "dependency snapshot changed; replace the active authority before compiling",
                    reason_code="DEPENDENCY_SNAPSHOT_CHANGED",
                )
            return live
        snapshot = _capture_dependency_snapshot(root)
        if not snapshot.revision and (snapshot.paths or (root / ".git").exists() or (root / ".git").is_symlink()):
            raise EngineeringContextAuthorityError(
                "dependency HEAD cannot be authenticated", reason_code="DEPENDENCY_HEAD_UNVERIFIABLE"
            )
        prepared = _PreparedDependencySnapshot(snapshot, _prepared_graph(snapshot))
        _live_snapshots[root] = prepared
        return prepared


_Observation = TypeVar("_Observation")


class SelectionObserver(Protocol):
    """Diagnostic callbacks, never a dependency of normal selection."""

    def event(self, kind: str, key: str, value: str) -> None: ...

    def capture(self, operation: Callable[[], _Observation]) -> _Observation | None: ...


def _capture_selection(
    observer: SelectionObserver | None, operation: Callable[[], _Observation]
) -> _Observation | None:
    if observer is not None:
        try:
            return observer.capture(operation)
        except Exception:  # noqa: BLE001 - optional observation
            pass
    return None


def _selection_event(observer: SelectionObserver | None, kind: str, key: str, value: str) -> None:
    """Optional diagnostic sink; it is never an input to the selection."""
    if observer is not None:
        try:
            observer.event(kind, key, value)
        except Exception:  # noqa: BLE001 - observations have no decision authority
            pass


def _dependency_query(
    snapshot: _DependencySnapshot,
    graph: _DependencyGraph,
    changed_paths: Sequence[str],
    *,
    observer: SelectionObserver | None = None,
) -> DependencyImpact:
    initial = tuple(sorted(set(changed_paths)))
    if snapshot.inventory_error:
        return DependencyImpact(initial, (snapshot.inventory_error,), 0)
    safe_paths = graph.safe_paths
    reverse = graph.reverse
    uncertain = graph.uncertain
    unreadable = graph.unreadable
    indexed = graph.indexed
    affected: set[str] = set(initial)
    frontier = deque()
    unresolved: set[str] = set()
    if snapshot.revision_required and not snapshot.revision:
        unresolved.add("dependency HEAD unavailable")
    for change in initial:
        matches = {name for name in safe_paths if _path_intersects(change, name)}
        if not matches:
            unresolved.add(change)
        affected.update(matches)
        ordered_matches = sorted(matches)
        frontier.extend(ordered_matches)
        if observer is not None:
            for name in ordered_matches:
                _selection_event(observer, "seed", name, change)
    # The full transitive closure governs existing contract selection and
    # hosted full-suite ordering. For fast local discovery, start with changed
    # inputs and their immediate executable consumers, not every unrelated
    # downstream symbol of a shared dependency.
    priority = set(affected) - {"docs/DEFECT_REGISTRY.json"}
    for producer in tuple(priority):
        priority.update(reverse.get(producer, ()))
    while frontier:
        producer = frontier.popleft()
        for consumer in sorted(reverse.get(producer, ())):
            if consumer not in affected:
                affected.add(consumer)
                frontier.append(consumer)
                if observer is not None:
                    _selection_event(observer, "edge", consumer, producer)
    # A dynamic call in a reached module is an unresolved dependency, not a
    # reason to pretend the static graph is exhaustive. Full proof stays due.
    unresolved.update(unreadable)
    unresolved.update(uncertain.intersection(affected))
    return DependencyImpact(tuple(sorted(affected)), tuple(sorted(unresolved)), indexed, tuple(sorted(priority)))


def dependency_impact(
    root: Path,
    changed_paths: Sequence[str],
    *,
    tracked_paths: Sequence[str] | None = None,
    observer: SelectionObserver | None = None,
) -> DependencyImpact:
    """Use the same exact-content graph for DPM and SPM; ambiguity stays full-required."""
    snapshot = _capture_dependency_snapshot(root, tracked_paths)
    return _dependency_query(snapshot, _prepared_graph(snapshot), changed_paths, observer=observer)


def related_test_nodes(
    root: Path,
    changed_paths: Sequence[str],
    impact: DependencyImpact,
    *,
    changed_symbols: Mapping[str, frozenset[str] | None] | None = None,
    observer: SelectionObserver | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Select direct, symbol-bound tests; retain indirect contracts separately.

    The transitive file closure still drives registered consumer obligations and
    full-suite ordering. A module-level indirect import alone cannot establish
    that every test executes the affected path (especially nested DPM callers).
    Unclassified paths remain explicitly due in full hosted proof.
    """
    sources = set(changed_paths) - {"docs/DEFECT_REGISTRY.json"}
    modules: dict[str, frozenset[str] | None] = {}
    module_sources: dict[str, set[str]] = {}
    leaf_sources: dict[str, set[str]] = {}
    leaves = {Path(path).name for path in sources}

    def remember_source(index: dict[str, set[str]], key: str, path: str) -> None:
        index.setdefault(key, set()).add(path)

    def locate_literal(literal: str) -> str:
        paths = set(leaf_sources.get(literal, ())) | set(module_sources.get(literal, ()))
        return next(iter(paths)) if len(paths) == 1 else ""

    def merge_origins(dest: dict[str, set[str]], src: Mapping[str, set[str]]) -> None:
        for alias, paths in src.items():
            dest.setdefault(alias, set()).update(paths)

    def symbol_parents(
        refs: Mapping[str, set[str]], expanded: set[str], affected: set[str], direct_hits: set[str]
    ) -> tuple[tuple[str, str], ...]:
        return tuple(
            (symbol, min(refs[symbol].intersection(affected))) for symbol in sorted(expanded - affected - direct_hits)
        )

    for path in sources:
        if observer is not None:
            _capture_selection(observer, partial(remember_source, leaf_sources, Path(path).name, path))
        if path.endswith(".py"):
            exports = (changed_symbols or {}).get(path)
            for name in (path, path.removeprefix("src/"), path.removeprefix("scripts/")):
                module = name[:-3].replace("/", ".").removesuffix(".__init__")
                modules[module] = exports
                if observer is not None:
                    _capture_selection(observer, partial(remember_source, module_sources, module, path))

    def bindings(node: ast.AST) -> tuple[dict[str, frozenset[str] | None], set[str], dict[str, set[str]]]:
        aliases: dict[str, frozenset[str] | None] = {}
        direct: set[str] = set()
        origins: dict[str, set[str]] = {}

        def origin(name: str, module: str) -> None:
            if observer is not None:
                _capture_selection(
                    observer, lambda: origins.setdefault(name, set()).update(module_sources.get(module, ()))
                )

        for value in ast.walk(node):
            if isinstance(value, ast.Import):
                for alias in value.names:
                    if alias.name in modules:
                        aliases[alias.asname or alias.name] = modules[alias.name]
                        origin(alias.asname or alias.name, alias.name)
            elif isinstance(value, ast.ImportFrom):
                module = value.module or ""
                for alias in value.names:
                    imported = f"{module}.{alias.name}".strip(".")
                    if imported in modules:
                        aliases[alias.asname or alias.name] = modules[imported]
                        origin(alias.asname or alias.name, imported)
                    elif module in modules and alias.name != "*":
                        exports = modules[module]
                        if exports is None or alias.name in exports:
                            direct.add(alias.asname or alias.name)
                            origin(alias.asname or alias.name, module)
        return aliases, direct, origins

    def dotted(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = dotted(node.value)
            return f"{parent}.{node.attr}" if parent else ""
        return ""

    def references(node: ast.AST) -> set[str]:
        names = {value.id for value in ast.walk(node) if isinstance(value, ast.Name)}
        names.update(value.arg for value in ast.walk(node) if isinstance(value, ast.arg))
        names.update(
            value.attr
            for value in ast.walk(node)
            if isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id in {"self", "cls"}
        )
        return names

    def contains_affected(
        node: ast.AST,
        global_aliases: Mapping[str, frozenset[str] | None],
        global_direct: set[str],
        global_origins: Mapping[str, set[str]],
    ) -> tuple[str, str] | None:
        local_aliases, local_direct, local_origins = bindings(node)
        aliases = {**global_aliases, **local_aliases}
        direct = global_direct | local_direct

        def unique_origin(name: str) -> str:
            def locate() -> str:
                paths = set(global_origins.get(name, ())) | set(local_origins.get(name, ()))
                return next(iter(paths)) if len(paths) == 1 else ""

            return _capture_selection(observer, locate) or ""

        for value in ast.walk(node):
            if isinstance(value, ast.Name) and isinstance(value.ctx, ast.Load) and value.id in direct:
                return value.id, unique_origin(value.id)
            if isinstance(value, ast.Attribute):
                name = dotted(value)
                for alias, exports in aliases.items():
                    prefix = alias + "."
                    if name.startswith(prefix):
                        symbol = name[len(prefix) :].split(".", 1)[0]
                        if exports is None or symbol in exports:
                            return name, unique_origin(alias)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                if value.value.removeprefix("./") in sources or value.value in leaves or value.value in modules:
                    literal = value.value.removeprefix("./")
                    if literal in sources:
                        return value.value, literal
                    # The exact literal can also be a module or basename. Do
                    # not guess which changed file supplied an ambiguous alias.
                    return value.value, _capture_selection(observer, partial(locate_literal, value.value)) or ""
        return None

    selected: set[str] = set()
    unknown: set[str] = set()
    changed = set(changed_paths)
    for name in impact.affected_paths:
        if not (name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")):
            continue
        path = root / name
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("unconfined test source")
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError, ValueError):
            unknown.add(name)
            continue
        # Only top-level imports are global. Imports inside one test cannot
        # silently make every other test in the file a consumer.
        aliases: dict[str, frozenset[str] | None] = {}
        direct: set[str] = set()
        origins: dict[str, set[str]] = {}
        symbols: dict[str, ast.AST] = {}
        tests: list[tuple[str, ast.AST]] = []
        for statement in tree.body:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                module_aliases, module_direct, module_origins = bindings(statement)
                aliases.update(module_aliases)
                direct.update(module_direct)
                if observer is not None:

                    _capture_selection(observer, partial(merge_origins, origins, module_origins))
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols[statement.name] = statement
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name.startswith(
                    "test_"
                ):
                    tests.append((statement.name, statement))
                elif isinstance(statement, ast.ClassDef) and statement.name.startswith("Test"):
                    for member in statement.body:
                        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith(
                            "test_"
                        ):
                            tests.append((f"{statement.name}::{member.name}", member))
            elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
                for target in statement.targets if isinstance(statement, ast.Assign) else [statement.target]:
                    if isinstance(target, ast.Name):
                        symbols[target.id] = statement
        # One direct test's import must never infect the entire module. Resolve
        # named helpers, fixtures and assignments by their actual use.
        affected: set[str] = set()
        direct_hits: set[str] = set()
        for symbol, node in symbols.items():
            match = contains_affected(node, aliases, direct, origins)
            if match is not None:
                direct_hits.add(symbol)
                if observer is not None:
                    _selection_event(observer, "symbol", f"{name}::{symbol}", match[0])
                    _selection_event(observer, "origin", f"{name}::{symbol}", match[1])
        refs = {symbol: references(node) for symbol, node in symbols.items()}
        while True:
            expanded = direct_hits | {symbol for symbol, names in refs.items() if names.intersection(affected)}
            if expanded <= affected:
                break
            if observer is not None:
                parents = _capture_selection(
                    observer,
                    partial(symbol_parents, refs, expanded, affected, direct_hits),
                )
                for symbol, parent in parents or ():
                    _selection_event(observer, "symbol_edge", f"{name}::{symbol}", f"{name}::{parent}")
            affected.update(expanded)
        local: set[str] = set()
        for selector, node in tests:
            key = f"{name}::{selector}"
            if name in changed:
                changed_declarations = (changed_symbols or {}).get(name)
                if changed_declarations is None or selector.split("::", 1)[0] in changed_declarations:
                    local.add(key)
                    _selection_event(observer, "focused_changed", key, name)
                    continue
                # Independently changed product symbols are checked below.
                # Explicit registered obligations and full hosted proof are
                # never narrowed by this early-focus projection.
            match = contains_affected(node, aliases, direct, origins)
            if match is not None:
                local.add(key)
                if observer is not None:
                    _selection_event(observer, "focused", key, match[0])
                    _selection_event(observer, "origin", key, match[1])
                continue
            hits = references(node).intersection(affected)
            if hits:
                local.add(key)
                if observer is not None:
                    parent = _capture_selection(observer, partial(min, hits))
                    if parent is not None:
                        _selection_event(observer, "focused_helper", key, f"{name}::{parent}")
        selected.update(local)
        if not local or len(local) < len(tests):
            unknown.add(name)
    return tuple(sorted(selected)), tuple(sorted(unknown))


def _required_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EngineeringContextAuthorityError(f"{name} must be non-empty text")
    return value.strip()


def _path_intersects(left: str, right: str) -> bool:
    left = left.rstrip("/")
    right = right.rstrip("/")
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _intersects_path_index(path: str, ordered: tuple[str, ...], members: frozenset[str]) -> bool:
    """Exact equivalent of any(_path_intersects(path, other)) over the index."""
    path = path.rstrip("/")
    if path in members:
        return True
    prefix = path + "/"
    position = bisect_left(ordered, prefix)
    if position < len(ordered) and ordered[position].startswith(prefix):
        return True
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        if path in members:
            return True
    return False


def _is_file_leaf(path: str) -> bool:
    """Whether a changed_paths entry names an exact file rather than a directory.

    This is the only trusted, structural signal this module has for how
    precisely a family's applicability actually pins down the task at hand:
    a bare root like ``scripts/`` matches every file ever added under it,
    while ``scripts/hunter_review_orchestrator.py`` cannot mean anything
    broader than that one file. Neither caller-supplied task prose nor any
    external heuristic is consulted -- see the module docstring.

    Uses the registry's own trailing-slash convention (every directory root
    in ``docs/DEFECT_REGISTRY.json`` is written with a trailing ``/``, every
    file entry without one), rather than inspecting the leaf name for a dot:
    a dot-based test misclassifies dotfile directory roots like ``.github/``
    or ``.githooks/`` as exact files (their leaf name itself starts with a
    literal ``.``), and misclassifies an extensionless real file (a
    ``Dockerfile`` or ``Makefile``) as a directory.
    """

    return not path.endswith("/")


def _specificity(matched_paths: list[str]) -> tuple[bool, int, int]:
    """The best (is_file, depth, length) reading among a family's own matches.

    Used only to break ties in bounded selection -- never to decide whether a
    family is applicable, which stays the unchanged structural path-intersect
    test above.
    """

    best = (False, 0, 0)
    for path in matched_paths:
        candidate = (_is_file_leaf(path), path.rstrip("/").count("/") + 1, len(path))
        if candidate > best:
            best = candidate
    return best


def _lifecycle_rank(lifecycle: str) -> int:
    return _LIFECYCLE_RANK.get(lifecycle, -1)


class EngineeringContextAuthority:
    """Compile machine-owned prevention context for a governed engineering route."""

    def __init__(
        self,
        *,
        registry_path: Path = DEFAULT_DEFECT_REGISTRY_PATH,
        knowledge_overlay: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """``knowledge_overlay``: registry-shaped entries from the verified anchored knowledge ledger (ADR 0039 L2).

        They pass the same structural validation, path applicability and bounded selection as registry
        families, so prevention knowledge from an unmerged PR reaches a task before its model runs.
        """
        self._registry_path = Path(registry_path)
        # Production composes its first authority before serving requests;
        # per-authorization overlay authorities share only this inert graph,
        # never the live knowledge overlay or signed dispatch decision.
        self._prepared_dependency = _prepare_authority_snapshot(self._registry_path.parent.parent)
        self._overlay = tuple(dict(entry) for entry in knowledge_overlay)
        for entry in self._overlay:
            if not str(entry.get("id", "")).startswith(("KC-", "KF-")):
                raise EngineeringContextAuthorityError(
                    "knowledge overlay entries must use the KC-/KF- namespaces",
                    reason_code="INVALID_KNOWLEDGE_OVERLAY_NAMESPACE",
                )

    def _registry_payload(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise EngineeringContextAuthorityError(
                "defect registry is unavailable or malformed", reason_code="DEFECT_REGISTRY_INVALID"
            ) from error
        if not isinstance(payload, dict) or not isinstance(payload.get("families"), list):
            raise EngineeringContextAuthorityError(
                "defect registry families must be a list", reason_code="DEFECT_REGISTRY_INVALID"
            )
        return payload

    def _families(self, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if payload is None:
            payload = self._registry_payload()
        families: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in [*payload["families"], *self._overlay]:
            if not isinstance(raw, dict):
                raise EngineeringContextAuthorityError("defect family must be an object")
            identifier = _required_text("defect family id", raw.get("id"))
            if identifier in seen:
                raise EngineeringContextAuthorityError(
                    f"duplicate defect family: {identifier}", reason_code="DUPLICATE_DEFECT_FAMILY"
                )
            seen.add(identifier)
            applicability = raw.get("applicability")
            if not isinstance(applicability, dict):
                raise EngineeringContextAuthorityError(f"{identifier} applicability must be an object")
            changed_paths = applicability.get("changed_paths")
            if not isinstance(changed_paths, list) or not changed_paths:
                raise EngineeringContextAuthorityError(f"{identifier} changed_paths must be a non-empty list")
            if any(not isinstance(path, str) or not path.strip() for path in changed_paths):
                raise EngineeringContextAuthorityError(f"{identifier} changed_paths must contain non-empty text")
            prevention = raw.get("prevention")
            if not isinstance(prevention, dict):
                raise EngineeringContextAuthorityError(f"{identifier} prevention must be an object")
            boundary = _required_text(f"{identifier} prevention boundary", prevention.get("boundary"))
            if boundary not in CANONICAL_PREVENTION_BOUNDARIES:
                raise EngineeringContextAuthorityError(
                    f"{identifier} prevention boundary must be canonical: {boundary!r}"
                )
            _required_text(f"{identifier} title", raw.get("title"))
            _required_text(f"{identifier} invariant", raw.get("invariant"))
            lifecycle = _required_text(f"{identifier} lifecycle", raw.get("lifecycle"))
            if lifecycle not in CANONICAL_DEFECT_LIFECYCLES:
                raise EngineeringContextAuthorityError(f"{identifier} lifecycle must be canonical: {lifecycle!r}")
            equivalence_class = prevention.get("equivalence_class")
            if equivalence_class is not None and (
                not isinstance(equivalence_class, str) or not equivalence_class.strip()
            ):
                raise EngineeringContextAuthorityError(
                    f"{identifier} prevention equivalence_class must be a non-empty string when declared"
                )
            families.append(raw)
        return families

    @staticmethod
    def _mandatory_family_ids(payload: dict[str, Any], scope_paths: Sequence[str]) -> frozenset[str]:
        # Use the authored DPM obligations and the same exact path-membership
        # predicate as applicable_obligations. A broad allowed directory is
        # not a claim that every contained file is changed; DPM still expands
        # actual changes and transitive consumers at the publication boundary.
        # Registry fixtures without authored obligations retain advisory mode.
        obligations = payload.get("preventive_obligations", [])
        if not isinstance(obligations, list):
            raise EngineeringContextAuthorityError("preventive obligations must be a list")
        canonical_ids = {family["id"] for family in payload["families"]}
        required: set[str] = set()
        for obligation in obligations:
            if not isinstance(obligation, dict):
                raise EngineeringContextAuthorityError("preventive obligation must be an object")
            paths = obligation.get("changed_paths")
            families = obligation.get("families")
            if (
                not isinstance(paths, list)
                or not paths
                or not all(isinstance(path, str) and path.strip() for path in paths)
                or not isinstance(families, list)
                or not families
                or not all(isinstance(family, str) and family in canonical_ids for family in families)
            ):
                raise EngineeringContextAuthorityError("invalid preventive obligation scope or family identity")
            if any(path_matches_scope_entry(path, entry) for path in scope_paths for entry in paths):
                required.update(families)
        return frozenset(required)

    def adaptive_inventory(self, scope: TaskScopeContract) -> dict[str, Any]:
        """Lossless mandatory/direct rule incidence for exact parent file scopes.

        No task prose selects a rule. Existing authored mandatory obligations
        remain required, as does applicable signed overlay knowledge. Direct
        and indirect advisory families are preserved in the full inventory;
        never silently upgrade optional context into a new mandatory gate.
        Full canonical DPM validation remains required.
        Each required cross-path rule is delivered in every affected unit.
        This inventory grants no write authority.
        """
        if not isinstance(scope, TaskScopeContract) or scope.incompleteness():
            raise EngineeringContextAuthorityError("invalid adaptive exact scope")
        paths = tuple(scope.allowed_paths)
        if (
            len(set(paths)) != len(paths)
            or len(paths) > 256
            or len(scope.base_sha) != 40
            or any(c not in "0123456789abcdef" for c in scope.base_sha)
            or any(
                not p
                or not _is_file_leaf(p)
                or p.startswith(("/", "-"))
                or any(c in p for c in "*?[]\\")
                or Path(p).as_posix() != p
                or ".." in Path(p).parts
                or "." in Path(p).parts
                or any(path_matches_scope_entry(p, denied) for denied in scope.prohibited_paths)
                for p in paths
            )
            or any(a != b and path_matches_scope_entry(a, b) for a in paths for b in paths)
        ):
            raise EngineeringContextAuthorityError("adaptive delivery requires disjoint exact allowed file paths")
        prepared = self._prepared_dependency
        if self._registry_path.parent.parent.resolve() != prepared.snapshot.root or not _snapshot_matches(
            prepared.snapshot
        ):
            raise EngineeringContextAuthorityError(
                "dependency snapshot changed; prepare a new authority before compiling",
                reason_code="DEPENDENCY_SNAPSHOT_CHANGED",
            )
        payload = self._registry_payload()
        families = self._families(payload)

        def digest(value: Any) -> str:
            return hashlib.sha256(
                json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()

        canonical = {f["id"]: f for f in families}
        obligations = payload.get("preventive_obligations", [])
        all_mandatory = self._mandatory_family_ids(payload, paths)
        rules_by_path: dict[str, list[str]] = {}
        advisory_by_path: dict[str, list[str]] = {}
        selectors_by_path: dict[str, list[str]] = {}
        full_required = False
        for path in paths:
            impact = _dependency_query(prepared.snapshot, prepared.graph, (path,))
            full_required = full_required or impact.full_required
            direct = self._mandatory_family_ids(payload, (path,))
            required = set(direct)
            advisory: set[str] = set()
            for family in families:
                surface = family["applicability"]["changed_paths"]
                direct_match = any(_path_intersects(path, match) for match in surface)
                indirect_match = any(
                    _path_intersects(affected, match) for affected in impact.affected_paths for match in surface
                )
                if (direct_match or indirect_match) and (
                    str(family["id"]).startswith(("KC-", "KF-")) or not obligations
                ):
                    required.add(family["id"])
                elif direct_match or indirect_match:
                    advisory.add(family["id"])
            rules_by_path[path] = sorted(required)
            advisory_by_path[path] = sorted(advisory - required)
            selectors: set[str] = set()
            for obligation in obligations:
                if any(path_matches_scope_entry(path, entry) for entry in obligation["changed_paths"]):
                    for key in ("selectors", "consumer_selectors"):
                        values = obligation.get(key, [])
                        if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
                            raise EngineeringContextAuthorityError("invalid adaptive selector inventory")
                        selectors.update(values)
            selectors_by_path[path] = sorted(selectors)
        selected = {family for ids in rules_by_path.values() for family in ids}
        if not all_mandatory <= selected or not selected:
            raise EngineeringContextAuthorityError("adaptive required rule inventory is incomplete")
        advisory_selected = {family for ids in advisory_by_path.values() for family in ids}
        rules = {
            ident: {
                "id": ident,
                "invariant": canonical[ident]["invariant"],
                "prevention_boundary": canonical[ident]["prevention"]["boundary"],
            }
            for ident in sorted(selected | advisory_selected)
        }
        snapshot_digest = digest(
            {
                "registry": payload,
                "overlay": list(self._overlay),
                "revision": prepared.snapshot.revision,
                "paths": prepared.snapshot.paths,
                "sources": [
                    (name, hashlib.sha256(source.encode()).hexdigest() if source is not None else None)
                    for name, source in prepared.snapshot.sources
                ],
                "inventory_error": prepared.snapshot.inventory_error,
            }
        )
        return {
            "snapshot_sha256": snapshot_digest,
            "rules": rules,
            "rules_by_path": rules_by_path,
            "advisory_by_path": advisory_by_path,
            "selectors_by_path": selectors_by_path,
            "full_execution_required": full_required,
        }

    def compile(
        self,
        task_key: str,
        *,
        scope: TaskScopeContract,
        budget_bytes: int | None = None,
        context_size: Callable[[dict[str, object]], int] | None = None,
        preferred_array_budget: int | None = None,
    ) -> dict[str, object]:
        if task_key != ENGINEERING_IMPLEMENT_TASK_KEY:
            raise EngineeringContextAuthorityError(f"unsupported engineering context route: {task_key}")
        if not isinstance(scope, TaskScopeContract):
            raise EngineeringContextAuthorityError(
                "engineering implementation requires the canonical task scope contract"
            )
        incomplete = scope.incompleteness()
        if incomplete:
            raise EngineeringContextAuthorityError(incomplete, reason_code="INVALID_SCOPE_CONTRACT")
        if len(scope.base_sha) != 40 or any(c not in "0123456789abcdef" for c in scope.base_sha):
            raise EngineeringContextAuthorityError(
                "scope contract base_sha must be an exact lowercase commit SHA", reason_code="INVALID_SCOPE_CONTRACT"
            )
        implicit_direct = budget_bytes is None
        if implicit_direct:
            if context_size is not None:
                raise EngineeringContextAuthorityError("governed context measurement requires an explicit budget")
            budget_bytes = DEFAULT_PREVENTION_CONTEXT_MAX_BYTES
        if isinstance(budget_bytes, bool) or not isinstance(budget_bytes, int) or budget_bytes <= 0:
            raise EngineeringContextAuthorityError("prevention context budget_bytes must be a positive integer")
        if context_size is not None and not callable(context_size):
            raise EngineeringContextAuthorityError("governed context measurement must be callable")
        if preferred_array_budget is not None and (
            type(preferred_array_budget) is not int or preferred_array_budget <= 0 or context_size is None
        ):
            raise EngineeringContextAuthorityError("array budget preference requires a positive whole-context budget")

        # Context is compiled from the same structural closure as execution.
        # It expands knowledge, never the owner's allowed write paths.
        permitted_scope = tuple(
            entry
            for entry in scope.allowed_paths
            if not any(path_matches_scope_entry(entry, denied) for denied in scope.prohibited_paths)
        )
        # Do not silently use a stale graph (including uncommitted changes
        # under an unchanged HEAD). Preparing a new authority is a lifecycle
        # operation, not a fallback that rebuilds on the critical ACK path.
        prepared = self._prepared_dependency
        if self._registry_path.parent.parent.resolve() != prepared.snapshot.root or not _snapshot_matches(
            prepared.snapshot
        ):
            raise EngineeringContextAuthorityError(
                "dependency snapshot changed; prepare a new authority before compiling",
                reason_code="DEPENDENCY_SNAPSHOT_CHANGED",
            )
        impact = _dependency_query(prepared.snapshot, prepared.graph, permitted_scope)
        indirect_paths = tuple(
            path
            for path in impact.affected_paths
            if not any(path_matches_scope_entry(path, denied) for denied in scope.prohibited_paths)
        )
        indirect_members = frozenset(path.rstrip("/") for path in indirect_paths)
        indirect_ordered = tuple(sorted(indirect_members))
        candidates: list[dict[str, Any]] = []
        payload = self._registry_payload()
        families = self._families(payload)
        mandatory_ids = self._mandatory_family_ids(payload, permitted_scope)
        for family in families:
            paths = family["applicability"]["changed_paths"]

            def permitted(path: str) -> bool:
                intersections = [entry for entry in scope.allowed_paths if _path_intersects(path, entry)]
                if not intersections:
                    return False
                # A prohibition removes an applicability surface only when it
                # covers that whole allowed intersection. A nested prohibition
                # leaves the rest of a broader allowed surface applicable.
                return any(
                    not any(path_matches_scope_entry(candidate, prohibited) for prohibited in scope.prohibited_paths)
                    for candidate in intersections
                )

            matched = [path for path in paths if permitted(path)]
            direct_match = bool(matched)
            if not matched:
                matched = [path for path in paths if _intersects_path_index(path, indirect_ordered, indirect_members)]
            mandatory = family["id"] in mandatory_ids
            if not matched and not mandatory:
                continue
            # An authored obligation explicitly selected by the allowed path
            # governs all its family invariants, even when a family has a
            # different applicability surface. This never expands write scope.
            if mandatory and not matched:
                matched = paths
            prevention = family["prevention"]
            full_item: dict[str, object] = {
                "id": family["id"],
                "title": family["title"],
                "invariant": family["invariant"],
                "lifecycle": family["lifecycle"],
                "prevention_boundary": prevention["boundary"],
            }
            guard_reference = prevention.get("guard_reference")
            if guard_reference is not None:
                full_item["guard_reference"] = _required_text(f"{family['id']} guard_reference", guard_reference)
            compact_item: dict[str, object] = {
                "id": family["id"],
                "title": family["title"],
                "prevention_boundary": prevention["boundary"],
            }
            candidates.append(
                {
                    "id": family["id"],
                    "mandatory": mandatory,
                    "required_minimum": {
                        "id": family["id"],
                        "invariant": family["invariant"],
                        "prevention_boundary": prevention["boundary"],
                    },
                    "canonical_rule": family,
                    "specificity": _specificity(matched),
                    "direct_match": direct_match,
                    "lifecycle_rank": _lifecycle_rank(family["lifecycle"]),
                    "equivalence_class": prevention.get("equivalence_class"),
                    "full": full_item,
                    "compact": compact_item,
                }
            )
        if not candidates:
            raise EngineeringContextAuthorityError(
                "no applicable defect families for engineering implementation route",
                reason_code="NO_APPLICABLE_DEFECT_FAMILIES",
            )

        # Deduplication: within a group of families the registry explicitly
        # declares equivalent (same non-empty prevention.equivalence_class),
        # only the single best representative is ever rendered. This never
        # affects applicability -- every group member is still "applicable"
        # canonical knowledge -- it only stops the compiled prompt from
        # inlining the same prevention requirement's prose more than once.
        # The winner is chosen by the same priority bounded selection uses
        # below (most specific match, then most-advanced lifecycle, then id
        # as a final fully-deterministic tiebreak), never by registry order.
        def priority(entry: dict[str, Any]) -> tuple[Any, ...]:
            return (entry["direct_match"], entry["specificity"], entry["lifecycle_rank"], entry["id"])

        groups: dict[str, list[dict[str, Any]]] = {}
        singletons: list[dict[str, Any]] = []
        for entry in candidates:
            group_key = entry["equivalence_class"]
            if group_key is None or entry["mandatory"]:
                # An equivalence label must not erase a separately required
                # family identity or its exact registered invariant.
                singletons.append(entry)
            else:
                groups.setdefault(group_key, []).append(entry)
        rendered_entries = list(singletons)
        for members in groups.values():
            rendered_entries.append(max(members, key=priority))
        rendered_entries.sort(key=lambda entry: entry["id"])

        # The ledger may record the same exact path/claim on multiple PRs.
        # Preserve every signed finding identity in the selected-rule digest,
        # but render one prevention instruction for an identical invariant,
        # boundary and path set. This is semantic deduplication, not omission:
        # all aliases remain explicit and no different claim is coalesced.
        overlay_groups: dict[tuple[str, str, tuple[str, ...]], list[dict[str, Any]]] = {}
        for entry in rendered_entries:
            family = entry["canonical_rule"]
            if not str(entry["id"]).startswith("KF-"):
                continue
            overlay_key = (
                str(family["invariant"]),
                str(family["prevention"]["boundary"]),
                tuple(sorted(str(path) for path in family["applicability"]["changed_paths"])),
            )
            overlay_groups.setdefault(overlay_key, []).append(entry)
        overlay_aliases: dict[str, list[str]] = {}
        for members in overlay_groups.values():
            if len(members) > 1:
                identifiers = sorted(str(member["id"]) for member in members)
                overlay_aliases[identifiers[0]] = identifiers[1:]

        # Bind the COMPLETE applicable prevention set, including rules that
        # bounded rendering may later elide, to the existing compiled build
        # identity. The digest is audit evidence, not a substitute for executing
        # required regressions at pre-ready.
        selected_rules = [{"id": entry["id"], "rule": entry["canonical_rule"]} for entry in rendered_entries]
        selected_rules_digest = hashlib.sha256(
            json.dumps(selected_rules, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        # Bounded rendering: try full detail for every applicable entry first,
        # regardless of whether its match was through an exact file or a
        # directory root, and only degrade -- in deterministic,
        # lowest-priority-first steps -- once that genuinely does not fit.
        # A directory-matched family is never downgraded merely because it
        # matched through a directory; it is downgraded only when the budget
        # actually requires it, exactly like a file-matched family is.
        # Canonical knowledge is never deleted by this: every step below is a
        # rendering decision over the same `rendered_entries`, and a dropped
        # entry's id is still recorded so nothing disappears silently.
        def render(entry: dict[str, Any], full: bool) -> dict[str, object]:
            representative = alias_representatives.get(str(entry["id"]))
            if representative is not None and not entry["mandatory"]:
                return {"id": entry["id"], "same_prevention_as": representative}
            if full:
                return entry["full"]
            return entry["required_minimum"] if entry["mandatory"] else entry["compact"]

        # The direct API retains its bounded array measurement. The governed
        # routing path measures the complete context inside the actual prompt
        # envelope, including task serialization and the reserved completion.
        alias_representatives = {
            alias: representative for representative, aliases in overlay_aliases.items() for alias in aliases
        }

        def result_for(items: list[dict[str, object]], elided_ids: list[str], full_count: int) -> dict[str, object]:
            result: dict[str, object] = {
                "schema_version": ENGINEERING_CONTEXT_SCHEMA_VERSION,
                "task_key": task_key,
                "scope_task_id": scope.task_id,
                "scope_base_sha": scope.base_sha,
                "scope_allowed_paths": list(scope.allowed_paths),
                "scope_prohibited_paths": list(scope.prohibited_paths),
                "applicable_defect_families": sorted(items, key=lambda item: str(item["id"])),
                "selected_prevention_rules_sha256": selected_rules_digest,
                "execution_discipline": list(EXECUTION_DISCIPLINE_RULES),
                "dependency_coverage": {
                    "registered_families": len(families),
                    "applicable_families": len(candidates),
                    "rendered_families": len(items),
                    "fully_rendered_families": sum("invariant" in item for item in items),
                    "indexed_files": impact.indexed_files,
                    "full_execution_required": impact.full_required
                    or bool(elided_ids)
                    or full_count < len(rendered_entries),
                },
            }
            if overlay_aliases:
                result["identical_finding_aliases"] = overlay_aliases
            if elided_ids:
                result["elided_family_ids"] = sorted(elided_ids)
            return result

        def measure(items: list[dict[str, object]], elided_ids: list[str], full_count: int) -> int:
            if context_size is not None:
                measured = context_size(result_for(items, elided_ids, full_count))
                if type(measured) is not int or measured <= 0:
                    raise EngineeringContextAuthorityError("invalid governed context measurement")
                return measured
            return array_bytes(items)

        def array_bytes(items: list[dict[str, object]]) -> int:
            ordered = sorted(items, key=lambda item: str(item["id"]))
            return len(json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

        mandatory_floor = [entry["required_minimum"] for entry in rendered_entries if entry["mandatory"]]
        if {item["id"] for item in mandatory_floor} != mandatory_ids or len(mandatory_floor) != len(mandatory_ids):
            raise EngineeringContextAuthorityError("mandatory prevention inventory differs from authored obligations")
        optional_ids = [str(entry["id"]) for entry in rendered_entries if not entry["mandatory"]]

        def verified_result(
            items: list[dict[str, object]], elided_ids: list[str], full_count: int
        ) -> dict[str, object]:
            by_id = {item["id"]: item for item in items}
            if mandatory_ids.intersection(elided_ids) or any(
                by_id.get(item["id"], {}).get("invariant") != item["invariant"]
                or by_id.get(item["id"], {}).get("prevention_boundary") != item["prevention_boundary"]
                for item in mandatory_floor
            ):
                raise EngineeringContextAuthorityError(
                    "mandatory prevention invariant not rendered intact",
                    reason_code="PREVENTION_CONTEXT_BUDGET_EXCEEDED",
                )
            return result_for(items, elided_ids, full_count)

        minimum_bytes = measure(mandatory_floor, optional_ids, 0)
        if implicit_direct and minimum_bytes > budget_bytes:
            # This is canonical context for lineage/inspection, not a physical
            # prompt. Its necessary output grows with the exact applicable
            # mandatory floor. Do not iterate over optional detail or invent a
            # larger fixed ceiling. Unchanged selected-rules digest still
            # covers every selected rule, even the explicitly elided advisory
            # entries. The actual SPM route retains its independent real budget.
            return verified_result(mandatory_floor, optional_ids, 0)
        if minimum_bytes > budget_bytes:
            raise EngineeringContextBudgetError(
                f"mandatory prevention invariants require {minimum_bytes} bytes, exceeding the {budget_bytes}-byte budget; "
                "must preserve all registered rules: " + ", ".join(sorted(mandatory_ids)),
                measured_bytes=minimum_bytes,
                budget_bytes=budget_bytes,
            )

        included = list(rendered_entries)
        elided: list[str] = []
        full_ids = {entry["id"] for entry in included}

        def rendered_now() -> list[dict[str, object]]:
            return [render(entry, entry["id"] in full_ids) for entry in included]

        # The governed route has one actual physical envelope budget. An
        # advisory allocation preference cannot become a second rejection
        # condition when there is measured capacity left. The direct API
        # still measures its own explicit bounded array, and full mandatory
        # invariant equality is checked above and at finalization.
        def fits(items: list[dict[str, object]]) -> bool:
            return measure(items, elided, len(full_ids)) <= budget_bytes

        rendered = rendered_now()
        # Indirect context expands the applicable set, never displaces a
        # previously fully rendered direct contract. An elision is explicit
        # and requires execution rather than a silent claim of coverage.
        indirect = sorted(
            (entry for entry in included if not entry["direct_match"] and not entry["mandatory"]), key=priority
        )
        for entry in indirect:
            if fits(rendered):
                break
            full_ids.discard(entry["id"])
            rendered = rendered_now()
        for entry in indirect:
            if fits(rendered):
                break
            included.remove(entry)
            full_ids.discard(entry["id"])
            elided.append(str(entry["id"]))
            rendered = rendered_now()
        if not fits(rendered):
            # Tier 2: downgrade directory-matched (non-file-specific) entries
            # to compact, broadest/shortest/lowest-id first, until it fits or
            # none of them remain full.
            downgradable = sorted(
                (entry for entry in included if not entry["specificity"][0] and not entry["mandatory"]),
                key=priority,
            )
            for entry in downgradable:
                if fits(rendered):
                    break
                full_ids.discard(entry["id"])
                rendered = rendered_now()
        if not fits(rendered):
            # Tier 3: drop directory-matched entries entirely, broadest first,
            # until it fits or none remain.
            droppable = sorted(
                (entry for entry in included if not entry["specificity"][0] and not entry["mandatory"]),
                key=priority,
            )
            for entry in droppable:
                if fits(rendered):
                    break
                included.remove(entry)
                full_ids.discard(entry["id"])
                elided.append(str(entry["id"]))
                rendered = rendered_now()
        if not fits(rendered):
            # Tier 4: only file-specific entries remain full; downgrade them
            # to compact form, least-specific first, before failing closed.
            downgrade_order = sorted(
                (entry for entry in included if entry["id"] in full_ids),
                key=lambda entry: (entry["mandatory"], priority(entry)),
            )
            for entry in downgrade_order:
                if fits(rendered):
                    break
                full_ids.discard(entry["id"])
                rendered = rendered_now()
        # Last bounded tier: compact titles are descriptive metadata, not the
        # canonical invariant. Preserve every identity and enforcement boundary
        # while retaining the full canonical content in the signed digest.
        if not fits(rendered):
            for entry in included:
                if fits(rendered):
                    break
                if not entry["mandatory"] and entry["id"] not in full_ids and "title" in entry["compact"]:
                    entry["compact"] = {
                        "id": entry["id"],
                        "prevention_boundary": entry["canonical_rule"]["prevention"]["boundary"],
                    }
                    rendered = rendered_now()
        if mandatory_ids and not fits(rendered):
            # Required invariants are not advisory metadata. When even
            # optional identity-only records compete with the mandatory floor,
            # retain the exact rules and explicitly report optional elisions.
            for entry in sorted((entry for entry in included if not entry["mandatory"]), key=priority):
                if fits(rendered):
                    break
                included.remove(entry)
                full_ids.discard(entry["id"])
                elided.append(str(entry["id"]))
                rendered = rendered_now()
        final_bytes = measure(rendered, elided, len(full_ids))
        if not fits(rendered):
            overflow = final_bytes - budget_bytes
            largest = sorted(included, key=priority, reverse=True)[:3]
            message = (
                "governed prevention context for "
                f"{task_key} exceeds its {budget_bytes}-byte budget by {overflow} bytes even after full "
                "compaction; largest remaining contributors: " + ", ".join(str(entry["id"]) for entry in largest)
            )
            if final_bytes > budget_bytes:
                raise EngineeringContextBudgetError(message, measured_bytes=final_bytes, budget_bytes=budget_bytes)
            raise EngineeringContextAuthorityError(message, reason_code="PREVENTION_CONTEXT_BUDGET_EXCEEDED")
        return verified_result(rendered, elided, len(full_ids))

    def canonical_json(self, task_key: str, *, scope: TaskScopeContract, budget_bytes: int | None = None) -> str:
        return json.dumps(
            self.compile(task_key, scope=scope, budget_bytes=budget_bytes),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
