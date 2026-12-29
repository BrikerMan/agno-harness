"""Backend protocol and typed result models for ``agno_harness.sandbox``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from .config import SandboxConfig

SandboxState = Literal["missing", "running", "stopped", "other"]
HeartbeatCallback = Callable[[float, str], Awaitable[None] | None]


@dataclass(frozen=True)
class ExecResult:
    """Outcome of one Python execution inside a sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    elapsed_seconds: float
    truncated: bool = False
    recovery_hint: str | None = None


@dataclass(frozen=True)
class SandboxFileInfo:
    """Metadata for a single file inside the sandbox filesystem."""

    path: str
    size_bytes: int
    modified_at: str | None = None


@dataclass
class PreflightReport:
    """Health and readiness report for the host sandbox runtime."""

    ok: bool
    cli_version: str | None = None
    gateway_version: str | None = None
    sdk_version: str | None = None
    image_present: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@runtime_checkable
class SandboxBackend(Protocol):
    """Async transport boundary for creating and operating isolated sandboxes."""

    async def preflight_check(self, config: SandboxConfig) -> PreflightReport: ...

    async def get_state(self, name: str, *, workspace: str) -> SandboxState: ...

    async def create_sandbox(self, name: str, config: SandboxConfig) -> None: ...

    async def start_sandbox(self, name: str, *, workspace: str) -> None: ...

    async def stop_sandbox(self, name: str, *, workspace: str) -> None: ...

    async def delete_sandbox(self, name: str, *, workspace: str) -> None: ...

    async def exec_python(
        self,
        name: str,
        code: str,
        *,
        workspace: str,
        python_bin: str,
        timeout_seconds: int,
        max_output_bytes: int,
        heartbeat_interval_seconds: int = 12,
        on_heartbeat: HeartbeatCallback | None = None,
        workdir: str = "/sandbox",
    ) -> ExecResult: ...

    async def list_files(
        self,
        name: str,
        directory: str,
        *,
        workspace: str,
        python_bin: str,
    ) -> list[SandboxFileInfo]: ...

    async def upload_file(
        self,
        name: str,
        local_path: Path,
        sandbox_path: str,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/data",
    ) -> str: ...

    async def download_file(
        self,
        name: str,
        sandbox_path: str,
        local_path: Path,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/outputs",
    ) -> Path: ...

    async def add_egress_endpoint(
        self,
        name: str,
        host: str,
        *,
        port: int = 443,
        workspace: str,
        binaries: Sequence[str] | None = None,
    ) -> None: ...


__all__ = [
    "ExecResult",
    "HeartbeatCallback",
    "PreflightReport",
    "SandboxBackend",
    "SandboxFileInfo",
    "SandboxState",
]
