"""Filesystem ingress for regular artifacts under a caller-independent root."""

from __future__ import annotations

import os
import stat
from pathlib import Path

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def read_scoped_file(candidate: Path, roots: tuple[Path, ...], *, limit: int) -> bytes:
    """Open relative to pinned directory descriptors, without following child symlinks."""
    if ".." in candidate.parts or len(candidate.parts) > 24 or limit <= 0:
        raise ValueError("input outside trusted roots")
    absolute = candidate.absolute()
    for root in roots:
        # Keep the caller-facing path spelling for matching (e.g. /var on macOS).
        lexical_root = root.absolute()
        if not absolute.is_relative_to(lexical_root):
            continue
        parts = absolute.relative_to(lexical_root).parts
        if not parts:
            raise ValueError("input must be a regular file")
        directory = os.open(lexical_root.resolve(strict=True), _DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, _DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            descriptor = os.open(parts[-1], _FILE, dir_fd=directory)
            with os.fdopen(descriptor, "rb") as source:
                status = os.fstat(source.fileno())
                if not stat.S_ISREG(status.st_mode) or status.st_size > limit:
                    raise ValueError("input must be a bounded regular file")
                result = source.read(limit + 1)
                if len(result) > limit:
                    raise ValueError("input exceeds its byte limit")
                return result
        finally:
            os.close(directory)
    raise ValueError("input outside trusted roots")
