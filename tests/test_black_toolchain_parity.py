"""Issue #790 / #794: the Black toolchain must be version-consistent and patched everywhere.

The CI adjudicator installs Black from ``requirements/ci-constraints.txt`` while the
package metadata in ``pyproject.toml`` declares the supported Black range. When those
two disagree the hosted Pre-PR gate formats with a different (and, at 26.3.1,
vulnerable) Black than the local push toolchain, so exact-HEAD formatting parity is
lost and a known-vulnerable release is reintroduced. These checks bind the two
declarations together and forbid the vulnerable 26.3.1 pin from returning.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VULNERABLE_VERSION = "26.3.1"
SECURE_MINIMUM = "26.10.1"

_BLACK_PIN = re.compile(r"\bblack==(?P<version>[0-9][0-9A-Za-z.\-]*)")


def _pyproject_black_spec() -> str:
    document = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    specs = [spec for spec in document["project"]["optional-dependencies"]["dev"] if spec.startswith("black")]
    assert len(specs) == 1, "exactly one black entry: no version skew"
    return specs[0]


def _constraints_black_lines() -> list[str]:
    lines = (ROOT / "requirements" / "ci-constraints.txt").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip().startswith("black==")]


def _dockerfile_black_pins() -> list[tuple[str, str]]:
    """Every ``black==`` pin declared in a Dockerfile consumer, as (path, version).

    Docker consumers install Black explicitly *and* against the shared constraints
    file, so a stale pin there (e.g. the broker's 26.3.1) makes dependency
    resolution fail or silently reintroduce the vulnerable release. Enumerating the
    Dockerfiles keeps this parity check bound to the real consumers, not only the
    pyproject/requirements declarations.
    """
    pins: list[tuple[str, str]] = []
    for path in sorted(ROOT.rglob("Dockerfile*")):
        if any(part in {".git", "node_modules", ".venv", "push-venv"} for part in path.parts):
            continue
        for match in _BLACK_PIN.finditer(path.read_text(encoding="utf-8")):
            pins.append((str(path.relative_to(ROOT)), match.group("version")))
    return pins


def test_pyproject_requires_the_secure_black_minimum() -> None:
    spec = _pyproject_black_spec()
    assert spec == f"black>={SECURE_MINIMUM},<27"


def test_ci_constraints_pin_the_secure_black_release() -> None:
    lines = _constraints_black_lines()
    assert lines == [f"black=={SECURE_MINIMUM}"]


def test_pyproject_and_ci_constraints_cannot_disagree() -> None:
    spec = _pyproject_black_spec()
    (constraint,) = _constraints_black_lines()
    pinned_version = constraint.removeprefix("black==")
    assert f">={pinned_version}," in spec


def test_every_dockerfile_black_pin_matches_the_secure_release() -> None:
    pins = _dockerfile_black_pins()
    assert pins, "the broker Dockerfile consumer must be covered by this parity check"
    mismatched = [(path, version) for path, version in pins if version != SECURE_MINIMUM]
    assert mismatched == [], f"Dockerfile Black pins disagree with the secure release: {mismatched}"


def test_vulnerable_black_release_is_excluded_everywhere() -> None:
    (constraint,) = _constraints_black_lines()
    pinned_version = constraint.removeprefix("black==")
    assert pinned_version != VULNERABLE_VERSION
    assert f">{VULNERABLE_VERSION}" not in _pyproject_black_spec()
    for path, version in _dockerfile_black_pins():
        assert version != VULNERABLE_VERSION, f"{path} reintroduces the vulnerable Black {version}"
