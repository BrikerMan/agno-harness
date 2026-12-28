"""Agno Toolkit exposing isolated sandbox execution, file listing, export, and egress tools."""

from __future__ import annotations

import json
import os
import posixpath
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from agno.tools.toolkit import Toolkit

from ..runtime.modules.streamui import resolve_artifact_dir
from ..runtime.scope import RunScope, current_scope
from ..runtime.sidechannel import current_channel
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


class OpenShellSandboxToolkit(Toolkit):
    """Agno Toolkit for isolated Python analytics inside an OpenShell sandbox.

    Always registers:
    - ``run_python(code, purpose, timeout_seconds=None)``
    - ``list_sandbox_files(subdir="all")``
    - ``export_artifact(sandbox_path, filename=None)``

    Conditionally registers ``request_egress_domain(host, reason)`` ONLY when
    ``config.mode == "scoped-egress"`` and ``config.allow_dynamic_egress != "off"``.
    When ``allow_dynamic_egress == "hitl"``, ``request_egress_domain`` is marked
    for Agno human-in-the-loop confirmation via ``requires_confirmation_tools``.
    """

    def __init__(
        self,
        session_manager: SandboxSessionManager,
        *,
        egress_guard: EgressGuard | None = None,
        artifact_root_dir: str | os.PathLike[str] | Callable[[RunScope], Path | str] | None = None,
        name: str = "openshell_sandbox",
        instructions: str | None = None,
        add_instructions: bool = True,
        **toolkit_kwargs: Any,
    ) -> None:
        self.session_manager = session_manager
        self.config = session_manager.config
        self.egress_guard = egress_guard or EgressGuard()
        self.artifact_root_dir = artifact_root_dir

        dynamic_egress_enabled = (
            self.config.mode == "scoped-egress" and self.config.allow_dynamic_egress != "off"
        )
        confirmation_tools = list(toolkit_kwargs.pop("requires_confirmation_tools", None) or [])
        if (
            dynamic_egress_enabled
            and self.config.allow_dynamic_egress == "hitl"
            and "request_egress_domain" not in confirmation_tools
        ):
            confirmation_tools.append("request_egress_domain")

        instruction_text = instructions or build_sandbox_instructions(self.config)
        super().__init__(
            name=name,
            instructions=instruction_text,
            add_instructions=add_instructions,
            requires_confirmation_tools=confirmation_tools or None,
            timeout=self.config.exec_timeout_seconds,
            **toolkit_kwargs,
        )

        self.register(self.run_python, name="run_python")
        self.register(self.list_sandbox_files, name="list_sandbox_files")
        self.register(self.export_artifact, name="export_artifact")
        if dynamic_egress_enabled:
            self.register(self.request_egress_domain, name="request_egress_domain")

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
        return json.dumps(payload, ensure_ascii=False, indent=2)

    async def list_sandbox_files(
        self,
        subdir: Literal["data", "outputs", "all"] = "all",
    ) -> str:
        """List persisted files in ``/sandbox/data`` and/or ``/sandbox/outputs``.

        Args:
            subdir: Which directory to list: ``"data"``, ``"outputs"``, or ``"all"``.
        """
        sandbox_name = await self.session_manager.ensure_ready()
        targets: list[tuple[str, str]] = []
        if subdir in ("data", "all"):
            targets.append(("data", self.config.data_dir))
        if subdir in ("outputs", "all"):
            targets.append(("outputs", self.config.outputs_dir))

        files_out: dict[str, list[dict[str, Any]]] = {}
        for label, directory in targets:
            entries = await self.session_manager.backend.list_files(
                sandbox_name,
                directory,
                workspace=self.config.workspace,
                python_bin=self.config.python_bin,
            )
            files_out[label] = [
                {
                    "path": item.path,
                    "size_bytes": item.size_bytes,
                    "modified_at": item.modified_at,
                }
                for item in entries
            ]
        self.session_manager.touch(sandbox_name)
        return json.dumps(
            {
                "status": "success",
                "sandbox": sandbox_name,
                "files": files_out,
            },
            ensure_ascii=False,
            indent=2,
        )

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
        if not dest_name or "/" in dest_name or "\\" in dest_name or dest_name in (".", ".."):
            return json.dumps(
                {
                    "status": "error",
                    "sandbox_path": normalized_source,
                    "error": f"Invalid export filename {filename!r}; must be a plain filename without path separators.",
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
        downloaded_path = await self.session_manager.backend.download_file(
            sandbox_name,
            normalized_source,
            local_target,
            workspace=self.config.workspace,
            allowed_root=self.config.outputs_dir,
        )
        self.session_manager.touch(sandbox_name)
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
        if self.config.mode != "scoped-egress" or self.config.allow_dynamic_egress == "off":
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
        await self.session_manager.backend.add_egress_endpoint(
            sandbox_name,
            normalized_host,
            port=443,
            workspace=self.config.workspace,
            binaries=self.config.binaries,
        )
        self.session_manager.touch(sandbox_name)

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
