"""Portable, credential-free capability validation for the existing runner toolchain."""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from hunter_resolution_reconcile_ingress import _workflow_input_path

CAPABILITIES = (
    (("pr", "view", "--help"), ("--repo", "--json", "--jq")),
    (("pr", "list", "--help"), ("--json", "--head")),
    (("pr", "create", "--help"), ("--base", "--head", "--draft", "--body-file")),
    (("api", "--help"), ("--method", "--input", "--paginate", "--jq")),
)
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


class ProvisioningFailure(RuntimeError):
    """The dependent application has not started; provisioning failed."""


def resolve_cli(*, env: Mapping[str, str] | None = None, system: str | None = None) -> Path:
    source = dict(os.environ if env is None else env)
    host = system or platform.system()
    if host not in {"Darwin", "Linux"}:
        raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: unsupported gh runner")
    with tempfile.TemporaryDirectory(prefix="hunter-gh-capabilities-") as directory:
        probe_env = {key: value for key, value in source.items() if key not in TOKEN_ENV}
        probe_env["GH_CONFIG_DIR"] = directory
        probe_env["HOMEBREW_NO_AUTO_UPDATE"] = "1"

        def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
            try:
                return subprocess.run(argv, capture_output=True, text=True, env=probe_env, timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: gh capability probe unavailable") from error

        # Homebrew's installed formula is the existing macOS provisioning source.
        # Do not search past an incompatible shim or modify it globally.
        brew = shutil.which("brew", path=source.get("PATH", "")) if host == "Darwin" else None
        if brew:
            prefix = run([brew, "--prefix", "gh"])
            root = Path(prefix.stdout.strip())
            if prefix.returncode or not root.is_absolute():
                raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: installed gh formula unavailable")
            executable = root / "bin" / "gh"
        else:
            found = shutil.which("gh", path=source.get("PATH", ""))
            if not found:
                raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: provision GitHub CLI before dependent work")
            executable = Path(found)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: provisioned gh is not executable")
        version = run([str(executable), "--version"])
        if version.returncode or not re.match(r"gh version [0-9]+\.[0-9]+", version.stdout):
            raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: selected gh lacks required CLI capability")
        for argv, flags in CAPABILITIES:
            result = run([str(executable), *argv])
            if result.returncode or any(flag not in result.stdout for flag in flags):
                raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: selected gh lacks required command capability")
        return executable.resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--github-path", action="store_true")
    args = parser.parse_args(argv)
    try:
        executable = resolve_cli()
        if args.github_path:
            output = os.environ.get("GITHUB_PATH")
            if not output:
                raise ProvisioningFailure("INFRA_PROVISIONING_FAILURE: GITHUB_PATH is required")
            target = _workflow_input_path(output, "GITHUB_PATH")
            with target.open("a", encoding="utf-8") as handle:
                handle.write(str(executable.parent) + "\n")
        print(executable)
        return 0
    except (ProvisioningFailure, OSError, ValueError) as error:
        detail = str(error)
        if not detail.startswith("INFRA_PROVISIONING_FAILURE:"):
            detail = "INFRA_PROVISIONING_FAILURE: " + detail
        print(detail, file=sys.stderr)
        return 86


if __name__ == "__main__":
    raise SystemExit(main())
