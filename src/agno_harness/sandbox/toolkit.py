"""Agno Toolkit exposing isolated sandbox execution, artifact export, and egress tools."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import uuid
import weakref
from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal

from agno.tools.toolkit import Toolkit

from ..runtime.modules.streamui import resolve_artifact_dir
from ..runtime.scope import RunScope, current_scope
from ..runtime.sidechannel import current_channel
from .config import DynamicEgressPolicy, SandboxMode, WorkspaceSyncMode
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

logger = logging.getLogger(__name__)

_SYNC_EXCLUDED_DIRS: frozenset[str] = frozenset(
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
_SYNC_ALLOWED_ENV_NAMES: frozenset[str] = frozenset({".env.example", ".env.sample"})
_SYNC_SECRET_EXACT_NAMES: frozenset[str] = frozenset(
    {".npmrc", ".pypirc", ".netrc", "credentials.json"}
)
_SYNC_SECRET_GLOBS: tuple[str, ...] = (
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
)


def _is_excluded_workspace_file(filename: str, *, allow_dotenv: bool = False) -> bool:
    """Return True when ``filename`` looks like a secret or credential file."""
    lower = filename.lower()
    if lower in _SYNC_ALLOWED_ENV_NAMES:
        return False
    if lower == ".env" or lower.startswith(".env."):
        return not allow_dotenv
    if lower in _SYNC_SECRET_EXACT_NAMES:
        return True
    return any(fnmatch(lower, pattern) for pattern in _SYNC_SECRET_GLOBS)


class OpenShellSandboxToolkit(Toolkit):
    """Agno Toolkit for isolated Python analytics inside an OpenShell sandbox.

    Registers strictly:
    - ``run_python(code, purpose, timeout_seconds=None)``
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

        if self.workspace_sync != WorkspaceSyncMode.OFF and self.host_workspace_dir is None:
            raise ValueError(
                "host_workspace_dir must be provided when workspace_sync is enabled "
                f"(workspace_sync={self.workspace_sync.value!r})."
            )

        self._sync_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._sync_generations: dict[str, int] = {}
        self._sync_in_snapshots: dict[str, dict[str, tuple[int, int]]] = {}
        self._sync_out_snapshots: dict[str, dict[str, tuple[int, str | None]]] = {}
        self._created_sync_dirs: dict[str, set[str]] = {}

        dynamic_egress_enabled = (
            self.config.mode == SandboxMode.SCOPED_EGRESS
            and self.config.allow_dynamic_egress != DynamicEgressPolicy.OFF
        )
        registered_tools: list[Callable[..., Any]] = [self.run_python, self.export_artifact]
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
            pending: list[tuple[str, Path, str, tuple[int, int]]] = []
            cumulative_bytes = 0
            resolved_root = host_dir.resolve()

            for current_root, dirnames, filenames in os.walk(resolved_root, followlinks=False):
                root_path = Path(current_root)
                rel_root = root_path.relative_to(resolved_root).as_posix()
                is_top_level = rel_root == "."

                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    if dname in _SYNC_EXCLUDED_DIRS:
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
                    size = int(st.st_size)
                    mtime_ns = int(st.st_mtime_ns)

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

                    if snapshot.get(rel_posix) == (size, mtime_ns):
                        continue

                    target_sandbox_path = validate_sandbox_subpath(
                        rel_posix, self.workspace_sandbox_dir
                    )
                    pending.append(
                        (rel_posix, resolved_file, target_sandbox_path, (size, mtime_ns))
                    )

            if not pending:
                return []

            needed_dirs = sorted(
                {posixpath.dirname(target) for _rel, _src, target, _sig in pending} - created_dirs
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
            for rel_posix, resolved_file, target_sandbox_path, sig in pending:
                await self.session_manager.backend.upload_file(
                    sandbox_name,
                    resolved_file,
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

    async def run_python(
        self,
        code: str,
        purpose: str,
        timeout_seconds: int | None = None,
    ) -> str:
        """Execute Python code inside the isolated session sandbox.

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
                await self._emit(
                    EVENT_SANDBOX_EXEC_FINISHED,
                    {
                        "execId": exec_id,
                        "sandbox": sandbox_name,
                        "purpose": purpose,
                        "exitCode": -1,
                        "error": str(exc),
                    },
                )
                return json.dumps(
                    {
                        "status": "error",
                        "sandbox": sandbox_name,
                        "purpose": purpose,
                        "error": str(exc),
                    },
                    ensure_ascii=False,
                    indent=2,
                )

            workspace_sync_error: str | None = None
            if self.workspace_sync == WorkspaceSyncMode.READ_WRITE:
                try:
                    await self._sync_workspace_out(sandbox_name)
                except Exception as exc:
                    logger.warning("Workspace sync-OUT failed for %s: %s", sandbox_name, exc)
                    workspace_sync_error = str(exc)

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
            "stdout": result.stdout,
            "stderr": result.stderr,
            "elapsed_seconds": result.elapsed_seconds,
            "truncated": result.truncated,
        }
        if result.recovery_hint:
            payload["recovery_hint"] = result.recovery_hint
        if synced_in:
            payload["synced_workspace_files"] = synced_in[:20]
            if len(synced_in) > 20:
                payload["synced_workspace_files_total"] = len(synced_in)
        if workspace_sync_error is not None:
            payload["workspace_sync_error"] = workspace_sync_error
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def export_artifact(
        self,
        sandbox_path: str,
        filename: str | None = None,
    ) -> str:
        """Download a generated deliverable from ``/sandbox/outputs`` to the host artifact directory.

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
