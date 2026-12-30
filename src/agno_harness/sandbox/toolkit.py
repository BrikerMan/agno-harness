"""Agno Toolkit exposing isolated sandbox execution, artifact export, and egress tools."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import posixpath
import tempfile
import uuid
import warnings
import weakref
from collections.abc import Callable, Sequence
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal

from agno.tools.toolkit import Toolkit

from ..runtime.modules.streamui import resolve_artifact_dir
from ..runtime.scope import RunScope, current_scope
from ..runtime.sidechannel import current_channel
from .config import (
    DynamicEgressPolicy,
    SandboxMode,
    WorkspaceSyncMode,
    normalize_dotenv_allowed_keys,
)
from .egress import EgressGuard
from .instructions import build_sandbox_instructions
from .lifecycle import SandboxSessionManager
from .module import (
    EVENT_SANDBOX_ARTIFACT_EXPORTED,
    EVENT_SANDBOX_EGRESS_UPDATED,
    EVENT_SANDBOX_EXEC_FINISHED,
    EVENT_SANDBOX_EXEC_HEARTBEAT,
    EVENT_SANDBOX_EXEC_STARTED,
    SandboxProgressEvent,
)
from .naming import validate_sandbox_subpath
from .redaction import SecretRedactor, filter_dotenv_content, harvest_dotenv_secrets

logger = logging.getLogger(__name__)

_CREDENTIAL_DIR_NAMES: frozenset[str] = frozenset({".ssh", ".aws", ".gnupg", ".kube"})
_SYNC_EXCLUDED_DIRS: frozenset[str] = (
    frozenset(
        {
            ".git",
            "__pycache__",
            ".venv",
            "node_modules",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
        }
    )
    | _CREDENTIAL_DIR_NAMES
)
_SYNC_ALLOWED_ENV_NAMES: frozenset[str] = frozenset({".env.example", ".env.sample"})
_SYNC_SECRET_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".pgpass",
        ".envrc",
        "credentials",
        "credentials.json",
    }
)
_SYNC_SECRET_GLOBS: tuple[str, ...] = (
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*.tfvars",
    "*.tfstate",
    "*.tfstate.*",
)

_REDACT_TEXT_MAX_BYTES = 5 * 1024 * 1024
_REDACT_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".json",
        ".csv",
        ".tsv",
        ".md",
        ".yaml",
        ".yml",
        ".log",
        ".html",
        ".svg",
        ".xml",
        ".ini",
        ".toml",
    }
)


def _is_dotenv_filename(filename: str) -> bool:
    """Return True when ``filename`` is a ``.env`` / ``.env.*`` file (excluding templates)."""
    lower = filename.lower()
    if lower in _SYNC_ALLOWED_ENV_NAMES:
        return False
    return lower == ".env" or lower.startswith(".env.")


def _is_credential_path(rel_path: str, *, allow_dotenv: bool = False) -> bool:
    """Return True when ``rel_path`` points to a secret/credential file or directory."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return False
    if any(part.lower() in _CREDENTIAL_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1].lower()
    if name in _CREDENTIAL_DIR_NAMES:
        return True
    if name in _SYNC_ALLOWED_ENV_NAMES:
        return False
    if name == ".env" or name.startswith(".env."):
        return not allow_dotenv
    if name in _SYNC_SECRET_EXACT_NAMES:
        return True
    return any(fnmatch(name, pattern) for pattern in _SYNC_SECRET_GLOBS)


def _is_excluded_workspace_file(filename: str, *, allow_dotenv: bool = False) -> bool:
    """Return True when ``filename`` looks like a secret or credential file."""
    return _is_credential_path(filename, allow_dotenv=allow_dotenv)


class OpenShellSandboxToolkit(Toolkit):
    """Agno Toolkit for isolated Python analytics inside an OpenShell sandbox.

    Registers strictly:
    - ``run_python_in_sandbox(code, purpose, timeout_seconds=None)``
    - ``export_artifact(sandbox_path, filename=None)``
    - ``request_egress_domain(host, reason)`` — ONLY when
      ``config.mode == SandboxMode.SCOPED_EGRESS`` and
      ``config.allow_dynamic_egress != DynamicEgressPolicy.OFF`` (marked for
      Agno HITL confirmation via ``requires_confirmation_tools`` when
      ``allow_dynamic_egress == DynamicEgressPolicy.HITL``).
    """

    def __init__(
        self,
        session_manager: SandboxSessionManager,
        *,
        egress_guard: EgressGuard | None = None,
        artifact_root_dir: str | os.PathLike[str] | Callable[[RunScope], Path | str] | None = None,
        host_workspace_dir: str | os.PathLike[str] | Callable[[RunScope], Path | str] | None = None,
        workspace_sync: WorkspaceSyncMode | Literal["off", "read-only", "read-write"] = (
            WorkspaceSyncMode.OFF
        ),
        workspace_sandbox_dir: str = "/sandbox/workspace",
        workspace_max_file_bytes: int = 50 * 1024 * 1024,
        workspace_max_total_bytes: int = 200 * 1024 * 1024,
        workspace_allow_dotenv: bool = False,
        workspace_dotenv_allowed_keys: Sequence[str] | None = None,
        redact_output: bool = True,
        redact_secrets: Sequence[str] | None = None,
        name: str = "openshell_sandbox",
        instructions: str | None = None,
        add_instructions: bool = True,
        **toolkit_kwargs: Any,
    ) -> None:
        self.session_manager = session_manager
        self.config = session_manager.config
        self.egress_guard = egress_guard or EgressGuard()
        self.artifact_root_dir = artifact_root_dir

        self.workspace_sync = WorkspaceSyncMode(workspace_sync)
        self.host_workspace_dir = host_workspace_dir
        self.workspace_sandbox_dir = validate_sandbox_subpath(workspace_sandbox_dir, "/sandbox")
        if workspace_max_file_bytes < 1:
            raise ValueError("workspace_max_file_bytes must be >= 1.")
        if workspace_max_total_bytes < 1:
            raise ValueError("workspace_max_total_bytes must be >= 1.")
        self.workspace_max_file_bytes = workspace_max_file_bytes
        self.workspace_max_total_bytes = workspace_max_total_bytes
        self.workspace_allow_dotenv = bool(workspace_allow_dotenv)
        self.workspace_dotenv_allowed_keys: tuple[str, ...] | None = (
            normalize_dotenv_allowed_keys(workspace_dotenv_allowed_keys)
            if workspace_dotenv_allowed_keys is not None
            else self.config.workspace_dotenv_allowed_keys
        )
        self.redact_output = bool(redact_output)
        self.redactor = SecretRedactor(secrets=redact_secrets or ())

        if self.workspace_allow_dotenv:
            if self.workspace_dotenv_allowed_keys is not None:
                logger.warning(
                    "OpenShellSandboxToolkit configured with workspace_allow_dotenv=True "
                    "(scoped to %d allowlisted key(s)). Prefer OpenShell gateway credential "
                    "providers whenever possible.",
                    len(self.workspace_dotenv_allowed_keys),
                )
            else:
                logger.warning(
                    "OpenShellSandboxToolkit configured with workspace_allow_dotenv=True without "
                    "workspace_dotenv_allowed_keys: host .env* files will be synced into the sandbox. "
                    "Prefer OpenShell gateway credential providers or set workspace_dotenv_allowed_keys.",
                )

        if self.workspace_sync != WorkspaceSyncMode.OFF and self.host_workspace_dir is None:
            raise ValueError(
                "host_workspace_dir must be provided when workspace_sync is enabled "
                f"(workspace_sync={self.workspace_sync.value!r})."
            )

        self._sync_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._sync_generations: dict[str, int] = {}
        self._sync_in_snapshots: dict[str, dict[str, tuple[int, int] | tuple[int, str]]] = {}
        self._sync_out_snapshots: dict[str, dict[str, tuple[int, str | None]]] = {}
        self._created_sync_dirs: dict[str, set[str]] = {}
        self._harvested_env_by_sandbox: dict[str, dict[str, set[str]]] = {}

        dynamic_egress_enabled = (
            self.config.mode == SandboxMode.SCOPED_EGRESS
            and self.config.allow_dynamic_egress != DynamicEgressPolicy.OFF
        )
        registered_tools: list[Callable[..., Any]] = [
            self.run_python_in_sandbox,
            self.export_artifact,
        ]
        if dynamic_egress_enabled:
            registered_tools.append(self.request_egress_domain)

        confirmation_tools = list(toolkit_kwargs.pop("requires_confirmation_tools", None) or [])
        if (
            dynamic_egress_enabled
            and self.config.allow_dynamic_egress == DynamicEgressPolicy.HITL
            and "request_egress_domain" not in confirmation_tools
        ):
            confirmation_tools.append("request_egress_domain")

        timeout_val = toolkit_kwargs.pop("timeout", self.config.exec_timeout_seconds)
        instruction_text = (
            instructions
            if instructions is not None
            else build_sandbox_instructions(
                self.config,
                workspace_sync=self.workspace_sync,
                workspace_sandbox_dir=self.workspace_sandbox_dir,
                workspace_allow_dotenv=self.workspace_allow_dotenv,
                workspace_dotenv_allowed_keys=self.workspace_dotenv_allowed_keys,
            )
        )
        super().__init__(
            name=name,
            tools=registered_tools,
            instructions=instruction_text,
            add_instructions=add_instructions,
            requires_confirmation_tools=confirmation_tools or None,
            timeout=timeout_val,
            **toolkit_kwargs,
        )

    def _refresh_redactor(self) -> None:
        all_harvested: set[str] = set()
        for per_file in self._harvested_env_by_sandbox.values():
            for values in per_file.values():
                all_harvested.update(values)
        self.redactor.set_harvested_secrets(all_harvested)

    def _redact_text(self, text: str) -> str:
        if not self.redact_output or not text:
            return text
        return self.redactor.redact(text)

    def _redact_file_if_text(self, local_path: Path, *, source_path: str | None = None) -> bool:
        """Scan small text deliverables through ``self.redactor`` before leaving them on host."""
        if not self.redact_output or not local_path.is_file():
            return False
        local_ext = local_path.suffix.lower()
        source_ext = posixpath.splitext(source_path)[1].lower() if source_path else ""
        if local_ext not in _REDACT_TEXT_EXTENSIONS and source_ext not in _REDACT_TEXT_EXTENSIONS:
            return False
        try:
            if local_path.stat().st_size > _REDACT_TEXT_MAX_BYTES:
                return False
            raw = local_path.read_bytes()
        except OSError:
            return False
        if b"\x00" in raw:
            return False
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False
        redacted = self.redactor.redact(text)
        if redacted == text:
            return False
        local_path.write_bytes(redacted.encode("utf-8"))
        logger.warning(
            "Redacted secret-like content from persisted deliverable %r.", str(local_path)
        )
        return True

    async def _emit(self, event_name: str, payload: dict[str, Any]) -> None:
        channel = current_channel()
        if channel is None or not getattr(channel, "enabled", True):
            return
        await channel.put(SandboxProgressEvent(event_name=event_name, payload=payload))

    def _resolve_host_artifact_dir(self) -> Path:
        scope = current_scope()
        root = self.artifact_root_dir
        if root is None and scope is not None:
            root = scope.data.get("artifact_root_dir")
        if root is None:
            thread_part = scope.thread_id if scope is not None else "default"
            root = Path("data/artifacts") / thread_part
        return resolve_artifact_dir(root, scope)

    def _resolve_host_workspace_dir(self) -> Path | None:
        if self.host_workspace_dir is None:
            return None
        return resolve_artifact_dir(self.host_workspace_dir, current_scope())

    def _sync_lock_for(self, sandbox_name: str) -> asyncio.Lock:
        lock = self._sync_locks.get(sandbox_name)
        if lock is None:
            lock = asyncio.Lock()
            self._sync_locks[sandbox_name] = lock
        return lock

    def _ensure_sync_generation(self, sandbox_name: str) -> None:
        gen = self.session_manager.generation(sandbox_name)
        if self._sync_generations.get(sandbox_name) != gen:
            self._sync_generations[sandbox_name] = gen
            self._sync_in_snapshots[sandbox_name] = {}
            self._sync_out_snapshots[sandbox_name] = {}
            self._created_sync_dirs[sandbox_name] = set()
            self._harvested_env_by_sandbox[sandbox_name] = {}
            self._refresh_redactor()

    async def _sync_workspace_in(self, sandbox_name: str) -> list[str]:
        """Incrementally upload new or changed host workspace files into ``workspace_sandbox_dir``."""
        if self.workspace_sync == WorkspaceSyncMode.OFF:
            return []

        host_dir = self._resolve_host_workspace_dir()
        if host_dir is None or not host_dir.exists() or not host_dir.is_dir():
            return []

        lock = self._sync_lock_for(sandbox_name)
        async with lock:
            self._ensure_sync_generation(sandbox_name)
            snapshot = self._sync_in_snapshots.setdefault(sandbox_name, {})
            created_dirs = self._created_sync_dirs.setdefault(sandbox_name, set())
            harvested_map = self._harvested_env_by_sandbox.setdefault(sandbox_name, {})
            seen_dotenv_files: set[str] = set()
            pending: list[
                tuple[str, Path | None, bytes | None, str, tuple[int, int] | tuple[int, str]]
            ] = []
            cumulative_bytes = 0
            resolved_root = host_dir.resolve()

            for current_root, dirnames, filenames in os.walk(resolved_root, followlinks=False):
                root_path = Path(current_root)
                rel_root = root_path.relative_to(resolved_root).as_posix()
                is_top_level = rel_root == "."

                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    if dname.lower() in _SYNC_EXCLUDED_DIRS:
                        continue
                    if (
                        is_top_level
                        and self.workspace_sync == WorkspaceSyncMode.READ_WRITE
                        and dname == "outputs"
                    ):
                        continue
                    candidate_dir = root_path / dname
                    if candidate_dir.is_symlink():
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    if _is_excluded_workspace_file(fname, allow_dotenv=self.workspace_allow_dotenv):
                        continue
                    child = root_path / fname
                    # Skip file symlinks completely so symlinks like notes.txt -> .env cannot bypass exclusions.
                    if child.is_symlink():
                        continue
                    try:
                        resolved_file = child.resolve(strict=True)
                    except OSError:
                        continue
                    if (
                        not resolved_file.is_relative_to(resolved_root)
                        or not resolved_file.is_file()
                    ):
                        continue

                    rel_posix = child.relative_to(resolved_root).as_posix()
                    try:
                        st = resolved_file.stat()
                    except OSError:
                        continue
                    raw_size = int(st.st_size)
                    mtime_ns = int(st.st_mtime_ns)

                    is_dotenv = self.workspace_allow_dotenv and _is_dotenv_filename(fname)
                    if is_dotenv and self.workspace_dotenv_allowed_keys is not None:
                        if raw_size > self.workspace_max_file_bytes:
                            logger.warning(
                                "Skipping host workspace file %r (%d bytes exceeds %d byte per-file limit).",
                                rel_posix,
                                raw_size,
                                self.workspace_max_file_bytes,
                            )
                            continue
                        try:
                            raw_text = resolved_file.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        filtered_text, _kept = filter_dotenv_content(
                            raw_text, self.workspace_dotenv_allowed_keys
                        )
                        filtered_bytes = filtered_text.encode("utf-8")
                        size = len(filtered_bytes)
                        if size > self.workspace_max_file_bytes:
                            logger.warning(
                                "Skipping host workspace file %r (%d bytes exceeds %d byte per-file limit).",
                                rel_posix,
                                size,
                                self.workspace_max_file_bytes,
                            )
                            continue
                        if cumulative_bytes + size > self.workspace_max_total_bytes:
                            logger.warning(
                                "Skipping host workspace file %r (cumulative size exceeds %d byte total limit).",
                                rel_posix,
                                self.workspace_max_total_bytes,
                            )
                            continue
                        cumulative_bytes += size
                        seen_dotenv_files.add(rel_posix)
                        harvested_map[rel_posix] = harvest_dotenv_secrets(filtered_text)
                        digest = hashlib.sha256(filtered_bytes).hexdigest()
                        sig: tuple[int, int] | tuple[int, str] = (size, digest)
                        if snapshot.get(rel_posix) == sig:
                            continue
                        target_sandbox_path = validate_sandbox_subpath(
                            rel_posix, self.workspace_sandbox_dir
                        )
                        pending.append((rel_posix, None, filtered_bytes, target_sandbox_path, sig))
                        continue

                    size = raw_size
                    if size > self.workspace_max_file_bytes:
                        logger.warning(
                            "Skipping host workspace file %r (%d bytes exceeds %d byte per-file limit).",
                            rel_posix,
                            size,
                            self.workspace_max_file_bytes,
                        )
                        continue
                    if cumulative_bytes + size > self.workspace_max_total_bytes:
                        logger.warning(
                            "Skipping host workspace file %r (cumulative size exceeds %d byte total limit).",
                            rel_posix,
                            self.workspace_max_total_bytes,
                        )
                        continue
                    cumulative_bytes += size

                    sig = (size, mtime_ns)
                    if is_dotenv:
                        seen_dotenv_files.add(rel_posix)
                        if snapshot.get(rel_posix) != sig or rel_posix not in harvested_map:
                            try:
                                raw_text = resolved_file.read_text(
                                    encoding="utf-8", errors="replace"
                                )
                                harvested_map[rel_posix] = harvest_dotenv_secrets(raw_text)
                            except OSError:
                                harvested_map.pop(rel_posix, None)

                    if snapshot.get(rel_posix) == sig:
                        continue

                    target_sandbox_path = validate_sandbox_subpath(
                        rel_posix, self.workspace_sandbox_dir
                    )
                    pending.append((rel_posix, resolved_file, None, target_sandbox_path, sig))

            for stale_env in set(harvested_map) - seen_dotenv_files:
                harvested_map.pop(stale_env, None)
            self._refresh_redactor()

            if not pending:
                return []

            needed_dirs = sorted(
                {posixpath.dirname(target) for _rel, _src, _data, target, _sig in pending}
                - created_dirs
            )
            ensure_dirs_fn = getattr(self.session_manager.backend, "ensure_directories", None)
            if needed_dirs and callable(ensure_dirs_fn):
                await ensure_dirs_fn(
                    sandbox_name,
                    needed_dirs,
                    workspace=self.config.workspace,
                    python_bin=self.config.python_bin,
                )
                created_dirs.update(needed_dirs)

            uploaded: list[str] = []
            for rel_posix, src_file, filtered_payload, target_sandbox_path, sig in pending:
                if filtered_payload is not None:
                    tmp_path: Path | None = None
                    try:
                        with tempfile.NamedTemporaryFile(
                            mode="wb",
                            prefix=".ah_dotenv_",
                            delete=False,
                        ) as tmp_file:
                            tmp_file.write(filtered_payload)
                            tmp_path = Path(tmp_file.name)
                        await self.session_manager.backend.upload_file(
                            sandbox_name,
                            tmp_path,
                            target_sandbox_path,
                            workspace=self.config.workspace,
                            allowed_root=self.workspace_sandbox_dir,
                        )
                    finally:
                        if tmp_path is not None:
                            with contextlib.suppress(OSError):
                                tmp_path.unlink()
                else:
                    assert src_file is not None
                    await self.session_manager.backend.upload_file(
                        sandbox_name,
                        src_file,
                        target_sandbox_path,
                        workspace=self.config.workspace,
                        allowed_root=self.workspace_sandbox_dir,
                    )
                snapshot[rel_posix] = sig
                uploaded.append(target_sandbox_path)

            return uploaded

    async def _sync_workspace_out(self, sandbox_name: str) -> list[Path]:
        """Download new or modified sandbox outputs into ``{host_workspace_dir}/outputs/``."""
        if self.workspace_sync != WorkspaceSyncMode.READ_WRITE:
            return []

        host_dir = self._resolve_host_workspace_dir()
        if host_dir is None:
            return []

        resolved_root = host_dir.resolve()
        raw_outputs = resolved_root / "outputs"
        if raw_outputs.is_symlink():
            logger.warning(
                "Refusing workspace sync-OUT: host outputs path %r is a symlink.",
                str(raw_outputs),
            )
            return []
        host_outputs_dir = raw_outputs.resolve()
        if not host_outputs_dir.is_relative_to(resolved_root):
            logger.warning(
                "Refusing workspace sync-OUT: host outputs path %r escapes workspace root %r.",
                str(host_outputs_dir),
                str(resolved_root),
            )
            return []

        lock = self._sync_lock_for(sandbox_name)
        async with lock:
            self._ensure_sync_generation(sandbox_name)
            out_snapshot = self._sync_out_snapshots.setdefault(sandbox_name, {})
            entries = await self.session_manager.backend.list_files(
                sandbox_name,
                self.config.outputs_dir,
                workspace=self.config.workspace,
                python_bin=self.config.python_bin,
            )

            downloaded: list[Path] = []
            cumulative_bytes = 0
            for entry in entries:
                try:
                    normalized = validate_sandbox_subpath(entry.path, self.config.outputs_dir)
                except ValueError:
                    continue

                rel = posixpath.relpath(normalized, self.config.outputs_dir)
                if (
                    not rel
                    or rel == "."
                    or rel.startswith("/")
                    or "\\" in rel
                    or "\x00" in rel
                    or ".." in rel.split("/")
                ):
                    continue

                if _is_credential_path(rel, allow_dotenv=False):
                    logger.warning(
                        "Skipping sync-OUT for blocked credential/secret path %r.",
                        rel,
                    )
                    continue

                size = max(0, int(entry.size_bytes))
                if size > self.workspace_max_file_bytes:
                    logger.warning(
                        "Skipping sync-OUT for %r (%d bytes exceeds %d byte per-file limit).",
                        rel,
                        size,
                        self.workspace_max_file_bytes,
                    )
                    continue
                if cumulative_bytes + size > self.workspace_max_total_bytes:
                    logger.warning(
                        "Skipping sync-OUT for %r (cumulative size exceeds %d byte total limit).",
                        rel,
                        self.workspace_max_total_bytes,
                    )
                    continue
                cumulative_bytes += size

                sig = (entry.size_bytes, entry.modified_at)
                if out_snapshot.get(rel) == sig:
                    continue

                local_target = (host_outputs_dir / rel).resolve()
                if not local_target.is_relative_to(host_outputs_dir):
                    continue

                local_target.parent.mkdir(parents=True, exist_ok=True)
                saved = await self.session_manager.backend.download_file(
                    sandbox_name,
                    normalized,
                    local_target,
                    workspace=self.config.workspace,
                    allowed_root=self.config.outputs_dir,
                )
                self._redact_file_if_text(saved, source_path=normalized)
                out_snapshot[rel] = sig
                downloaded.append(saved)

            return downloaded

    async def stage_file(
        self,
        local_path: str | Path,
        dest_name: str | None = None,
        *,
        user_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        """Host-side helper to upload a local file into ``/sandbox/data/`` (not an LLM tool)."""
        return await self.session_manager.stage_file(
            local_path,
            dest_name=dest_name,
            user_id=user_id,
            thread_id=thread_id,
        )

    async def run_python_in_sandbox(
        self,
        code: str,
        purpose: str,
        timeout_seconds: int | None = None,
    ) -> str:
        """Execute Python code inside the isolated session sandbox.

        Security boundary: never probe, print, encode, write to ``/sandbox/outputs``,
        or exfiltrate environment variables, ``.env*`` files, or credentials via
        stdout/stderr, artifacts, or network.

        Args:
            code: Python source code to execute.
            purpose: Short description of what this step computes or verifies.
            timeout_seconds: Optional per-call timeout override in seconds.
        """
        timeout = (
            timeout_seconds
            if timeout_seconds is not None and timeout_seconds > 0
            else self.config.exec_timeout_seconds
        )
        sandbox_name = await self.session_manager.ensure_ready()

        with self.session_manager.mark_active(sandbox_name):
            synced_in: list[str] = []
            if self.workspace_sync != WorkspaceSyncMode.OFF:
                synced_in = await self._sync_workspace_in(sandbox_name)

            exec_id = f"exec-{uuid.uuid4().hex[:12]}"

            await self._emit(
                EVENT_SANDBOX_EXEC_STARTED,
                {
                    "execId": exec_id,
                    "sandbox": sandbox_name,
                    "purpose": purpose,
                    "timeoutSeconds": timeout,
                },
            )

            async def _on_heartbeat(elapsed: float, status: str) -> None:
                self.session_manager.touch(sandbox_name)
                await self._emit(
                    EVENT_SANDBOX_EXEC_HEARTBEAT,
                    {
                        "execId": exec_id,
                        "sandbox": sandbox_name,
                        "purpose": purpose,
                        "elapsedSeconds": round(elapsed, 2),
                        "status": status,
                    },
                )

            try:
                result = await self.session_manager.backend.exec_python(
                    sandbox_name,
                    code,
                    workspace=self.config.workspace,
                    python_bin=self.config.python_bin,
                    timeout_seconds=timeout,
                    max_output_bytes=self.config.max_output_bytes,
                    heartbeat_interval_seconds=self.config.heartbeat_interval_seconds,
                    on_heartbeat=_on_heartbeat,
                )
                self.session_manager.touch(sandbox_name)
            except Exception as exc:
                redacted_error = self._redact_text(str(exc))
                await self._emit(
                    EVENT_SANDBOX_EXEC_FINISHED,
                    {
                        "execId": exec_id,
                        "sandbox": sandbox_name,
                        "purpose": purpose,
                        "exitCode": -1,
                        "error": redacted_error,
                    },
                )
                return json.dumps(
                    {
                        "status": "error",
                        "sandbox": sandbox_name,
                        "purpose": purpose,
                        "error": redacted_error,
                    },
                    ensure_ascii=False,
                    indent=2,
                )

            workspace_sync_error: str | None = None
            if self.workspace_sync == WorkspaceSyncMode.READ_WRITE:
                try:
                    await self._sync_workspace_out(sandbox_name)
                except Exception as exc:
                    redacted_sync_err = self._redact_text(str(exc))
                    logger.warning(
                        "Workspace sync-OUT failed for %s: %s", sandbox_name, redacted_sync_err
                    )
                    workspace_sync_error = redacted_sync_err

        redacted_stdout = self._redact_text(result.stdout)
        redacted_stderr = self._redact_text(result.stderr)
        redacted_hint = self._redact_text(result.recovery_hint) if result.recovery_hint else None

        await self._emit(
            EVENT_SANDBOX_EXEC_FINISHED,
            {
                "execId": exec_id,
                "sandbox": sandbox_name,
                "purpose": purpose,
                "exitCode": result.exit_code,
                "elapsedSeconds": result.elapsed_seconds,
                "truncated": result.truncated,
            },
        )

        payload: dict[str, Any] = {
            "status": "success" if result.exit_code == 0 else "error",
            "sandbox": sandbox_name,
            "purpose": purpose,
            "exit_code": result.exit_code,
            "stdout": redacted_stdout,
            "stderr": redacted_stderr,
            "elapsed_seconds": result.elapsed_seconds,
            "truncated": result.truncated,
        }
        if redacted_hint:
            payload["recovery_hint"] = redacted_hint
        if synced_in:
            payload["synced_workspace_files"] = synced_in[:20]
            if len(synced_in) > 20:
                payload["synced_workspace_files_total"] = len(synced_in)
        if workspace_sync_error is not None:
            payload["workspace_sync_error"] = workspace_sync_error
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def run_python(
        self,
        code: str,
        purpose: str,
        timeout_seconds: int | None = None,
    ) -> str:
        """Deprecated Python compatibility wrapper for :meth:`run_python_in_sandbox`.

        Not registered as an LLM tool.
        """
        warnings.warn(
            "OpenShellSandboxToolkit.run_python() is deprecated; use run_python_in_sandbox() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return await self.run_python_in_sandbox(
            code,
            purpose=purpose,
            timeout_seconds=timeout_seconds,
        )

    async def export_artifact(
        self,
        sandbox_path: str,
        filename: str | None = None,
    ) -> str:
        """Download a generated deliverable from ``/sandbox/outputs`` to the host artifact directory.

        Security boundary: only export non-sensitive deliverables generated under
        ``/sandbox/outputs``; credential files (``.env*``, private keys, keystores,
        cloud/SSH credentials) and raw secrets must never be exported.

        Args:
            sandbox_path: File path inside ``/sandbox/outputs`` (absolute or relative to outputs dir).
            filename: Optional destination filename inside the host artifact directory.
        """
        try:
            normalized_source = validate_sandbox_subpath(sandbox_path, self.config.outputs_dir)
        except ValueError as exc:
            return json.dumps(
                {
                    "status": "error",
                    "sandbox_path": sandbox_path,
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )

        dest_name = (filename or posixpath.basename(normalized_source)).strip()
        if (
            not dest_name
            or "\x00" in dest_name
            or "/" in dest_name
            or "\\" in dest_name
            or dest_name in (".", "..")
        ):
            return json.dumps(
                {
                    "status": "error",
                    "sandbox_path": normalized_source,
                    "error": f"Invalid export filename {filename!r}; must be a plain filename without path separators or null bytes.",
                },
                ensure_ascii=False,
                indent=2,
            )

        rel_source = posixpath.relpath(normalized_source, self.config.outputs_dir)
        if _is_credential_path(rel_source, allow_dotenv=False) or _is_credential_path(
            dest_name, allow_dotenv=False
        ):
            return json.dumps(
                {
                    "status": "error",
                    "sandbox_path": normalized_source,
                    "error": (
                        f"Export refused: {rel_source!r} (filename {dest_name!r}) matches a "
                        "blocked credential or secret file pattern."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )

        artifact_dir = self._resolve_host_artifact_dir()
        local_target = (artifact_dir / dest_name).resolve()
        if not local_target.is_relative_to(artifact_dir):
            return json.dumps(
                {
                    "status": "error",
                    "sandbox_path": normalized_source,
                    "error": f"Export destination {dest_name!r} escapes artifact directory.",
                },
                ensure_ascii=False,
                indent=2,
            )

        sandbox_name = await self.session_manager.ensure_ready()
        with self.session_manager.mark_active(sandbox_name):
            downloaded_path = await self.session_manager.backend.download_file(
                sandbox_name,
                normalized_source,
                local_target,
                workspace=self.config.workspace,
                allowed_root=self.config.outputs_dir,
            )
        self._redact_file_if_text(downloaded_path, source_path=normalized_source)
        size_bytes = downloaded_path.stat().st_size if downloaded_path.exists() else 0

        await self._emit(
            EVENT_SANDBOX_ARTIFACT_EXPORTED,
            {
                "sandbox": sandbox_name,
                "sandboxPath": normalized_source,
                "localPath": str(downloaded_path),
                "filename": dest_name,
                "sizeBytes": size_bytes,
            },
        )
        return json.dumps(
            {
                "status": "success",
                "sandbox": sandbox_name,
                "sandbox_path": normalized_source,
                "local_path": str(downloaded_path),
                "filename": dest_name,
                "size_bytes": size_bytes,
            },
            ensure_ascii=False,
            indent=2,
        )

    async def request_egress_domain(
        self,
        host: str,
        reason: str,
    ) -> str:
        """Request temporary read-only HTTPS egress to a public domain for this session sandbox.

        Args:
            host: Bare public hostname (e.g. ``api.github.com``). No IP addresses, wildcards, or internal hosts.
            reason: Concise explanation of why read-only access to this domain is needed.
        """
        if (
            self.config.mode != SandboxMode.SCOPED_EGRESS
            or self.config.allow_dynamic_egress == DynamicEgressPolicy.OFF
        ):
            return json.dumps(
                {
                    "status": "error",
                    "host": host,
                    "error": "Dynamic egress is disabled for this sandbox configuration.",
                },
                ensure_ascii=False,
                indent=2,
            )

        try:
            normalized_host = await self.egress_guard.validate_host(host, port=443)
        except ValueError as exc:
            return json.dumps(
                {
                    "status": "error",
                    "host": host,
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )

        sandbox_name = await self.session_manager.ensure_ready()
        with self.session_manager.mark_active(sandbox_name):
            await self.session_manager.backend.add_egress_endpoint(
                sandbox_name,
                normalized_host,
                port=443,
                workspace=self.config.workspace,
                binaries=self.config.binaries,
            )

        await self._emit(
            EVENT_SANDBOX_EGRESS_UPDATED,
            {
                "sandbox": sandbox_name,
                "host": normalized_host,
                "port": 443,
                "access": "read-only",
                "reason": reason,
            },
        )
        return json.dumps(
            {
                "status": "success",
                "sandbox": sandbox_name,
                "host": normalized_host,
                "port": 443,
                "access": "read-only",
                "reason": reason,
            },
            ensure_ascii=False,
            indent=2,
        )


__all__ = ["OpenShellSandboxToolkit"]
