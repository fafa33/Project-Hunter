# Issue #575 PR #788 surface variant

This directory is a descriptor-only overlay. It contains no product source and
supplies no executable code. The `MANIFEST.json` pins the repository-owned
executable variant in `tests/fixtures/issue_575/pr788_overlay_variant.py`, which
imports the candidate's canonical modules and adds only the PR #788-era surfaces
needed by the preventive regressions.
