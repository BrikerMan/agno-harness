"""Deterministic sandbox naming and POSIX path boundary enforcement."""

from __future__ import annotations

import hashlib
import posixpath

# OpenShell gRPC enforces a strict 19-character limit on sandbox names.
MAX_SANDBOX_NAME_LENGTH = 19


def make_sandbox_name(namespace: str, user_id: str, thread_id: str) -> str:
    """Return a deterministic, DNS-safe sandbox name ``sb-<12 hex chars>``.

    The output is always 15 lowercase ``[a-z0-9-]`` characters, strictly within
    OpenShell's 19-character gRPC name limit regardless of input length or
    characters.
    """
    payload = f"{namespace}\x00{user_id}\x00{thread_id}".encode()
    digest = hashlib.sha256(payload).hexdigest()[:12]
    name = f"sb-{digest}"
    assert len(name) <= MAX_SANDBOX_NAME_LENGTH
    return name


def validate_sandbox_subpath(
    path: str,
    allowed_root: str,
    *,
    allow_root: bool = False,
) -> str:
    """Normalize and validate a POSIX path inside ``allowed_root``.

    Rejects null bytes, Windows backslash separators, ``..`` traversal segments,
    and any path escaping ``allowed_root``. Relative paths are resolved beneath
    ``allowed_root``.
    """
    if "\x00" in path or "\x00" in allowed_root:
        raise ValueError("Sandbox paths must not contain null bytes.")
    if "\\" in path or "\\" in allowed_root:
        raise ValueError("Sandbox paths must use POSIX '/' separators.")

    root_clean = allowed_root.strip()
    if not root_clean.startswith("/"):
        raise ValueError(f"allowed_root must be an absolute POSIX path: {allowed_root!r}")
    if ".." in root_clean.split("/"):
        raise ValueError(f"allowed_root must not contain '..': {allowed_root!r}")
    norm_root = posixpath.normpath(root_clean)
    if norm_root != "/":
        norm_root = norm_root.rstrip("/")

    raw = path.strip()
    if not raw:
        raise ValueError("Sandbox path must not be empty.")

    if ".." in raw.split("/"):
        raise ValueError(f"Path traversal ('..') is not allowed in sandbox path: {path!r}")

    candidate = raw if raw.startswith("/") else posixpath.join(norm_root, raw)
    normalized = posixpath.normpath(candidate)

    if norm_root == "/":
        inside = normalized.startswith("/")
        is_exact_root = normalized == "/"
    else:
        is_exact_root = normalized == norm_root
        inside = is_exact_root or normalized.startswith(f"{norm_root}/")

    if not inside:
        raise ValueError(f"Sandbox path {path!r} escapes allowed root {norm_root!r}.")
    if is_exact_root and not allow_root:
        raise ValueError(
            f"Sandbox path {path!r} must reference a file or subdirectory inside {norm_root!r}."
        )
    return normalized


__all__ = [
    "MAX_SANDBOX_NAME_LENGTH",
    "make_sandbox_name",
    "validate_sandbox_subpath",
]
