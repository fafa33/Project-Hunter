# PR #788 product fixture (Issue #575)

This directory is a deterministic, repository-owned snapshot of the exact PR #788 product
modules that the Issue #575 preventive selectors import. It replaces an ambient local Git
object during deterministic tests: a clean candidate checkout does not contain that object.

`MANIFEST.json` pins the source commit and the SHA-256 of every snapshotted file. The test
helper verifies the manifest before materializing the overlay, so a stale or altered fixture
fails closed. The fixture intentionally contains the defective PR #788 implementations; the
three selectors are expected to detect those defects, not to pass against them.
