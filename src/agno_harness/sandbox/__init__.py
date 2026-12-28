"""Isolated Python analytics sandbox subsystem backed by OpenShell."""

from .config import DEFAULT_PREINSTALLED_PACKAGES, EndpointRule, SandboxConfig
from .egress import DEFAULT_BLOCKED_SUFFIXES, DNSResolver, EgressGuard
from .instructions import build_sandbox_instructions
from .lifecycle import SandboxSessionManager
from .module import (
    EVENT_SANDBOX_ARTIFACT_EXPORTED,
    EVENT_SANDBOX_EGRESS_UPDATED,
    EVENT_SANDBOX_EXEC_FINISHED,
    EVENT_SANDBOX_EXEC_HEARTBEAT,
    EVENT_SANDBOX_EXEC_STARTED,
    SandboxBridgeModule,
    SandboxProgressEvent,
)
from .naming import MAX_SANDBOX_NAME_LENGTH, make_sandbox_name, validate_sandbox_subpath
from .openshell_backend import OpenShellBackend, detect_recovery_hint, render_policy_yaml
from .protocol import (
    ExecResult,
    HeartbeatCallback,
    PreflightReport,
    SandboxBackend,
    SandboxFileInfo,
    SandboxState,
)
from .toolkit import OpenShellSandboxToolkit

__all__ = [
    "DEFAULT_BLOCKED_SUFFIXES",
    "DEFAULT_PREINSTALLED_PACKAGES",
    "DNSResolver",
    "EVENT_SANDBOX_ARTIFACT_EXPORTED",
    "EVENT_SANDBOX_EGRESS_UPDATED",
    "EVENT_SANDBOX_EXEC_FINISHED",
    "EVENT_SANDBOX_EXEC_HEARTBEAT",
    "EVENT_SANDBOX_EXEC_STARTED",
    "EgressGuard",
    "EndpointRule",
    "ExecResult",
    "HeartbeatCallback",
    "MAX_SANDBOX_NAME_LENGTH",
    "OpenShellBackend",
    "OpenShellSandboxToolkit",
    "PreflightReport",
    "SandboxBackend",
    "SandboxBridgeModule",
    "SandboxConfig",
    "SandboxFileInfo",
    "SandboxProgressEvent",
    "SandboxSessionManager",
    "SandboxState",
    "build_sandbox_instructions",
    "detect_recovery_hint",
    "make_sandbox_name",
    "render_policy_yaml",
    "validate_sandbox_subpath",
]
