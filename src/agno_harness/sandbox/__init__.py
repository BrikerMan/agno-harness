"""Isolated Python analytics sandbox subsystem backed by OpenShell."""

from .config import (
    DEFAULT_ANALYTICS_IMAGE,
    DEFAULT_OFFICE_IMAGE,
    DEFAULT_PREINSTALLED_PACKAGES,
    DEFAULT_SLIM_IMAGE,
    OFFICE_EXTRA_PACKAGES,
    OFFICE_PREINSTALLED_PACKAGES,
    SLIM_PREINSTALLED_PACKAGES,
    EndpointRule,
    SandboxConfig,
)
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
from .pptx import (
    GradientStop,
    ParsedLinearGradient,
    PptxEditabilityReport,
    SlideEditabilityStats,
    apply_native_gradients_to_pptx,
    build_ooxml_grad_fill_xml,
    css_angle_to_ooxml_ang,
    inspect_pptx_editability,
    parse_css_linear_gradient,
)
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
    "DEFAULT_ANALYTICS_IMAGE",
    "DEFAULT_BLOCKED_SUFFIXES",
    "DEFAULT_OFFICE_IMAGE",
    "DEFAULT_PREINSTALLED_PACKAGES",
    "DEFAULT_SLIM_IMAGE",
    "DNSResolver",
    "EVENT_SANDBOX_ARTIFACT_EXPORTED",
    "EVENT_SANDBOX_EGRESS_UPDATED",
    "EVENT_SANDBOX_EXEC_FINISHED",
    "EVENT_SANDBOX_EXEC_HEARTBEAT",
    "EVENT_SANDBOX_EXEC_STARTED",
    "EgressGuard",
    "EndpointRule",
    "ExecResult",
    "GradientStop",
    "HeartbeatCallback",
    "MAX_SANDBOX_NAME_LENGTH",
    "OFFICE_EXTRA_PACKAGES",
    "OFFICE_PREINSTALLED_PACKAGES",
    "OpenShellBackend",
    "OpenShellSandboxToolkit",
    "ParsedLinearGradient",
    "PptxEditabilityReport",
    "PreflightReport",
    "SLIM_PREINSTALLED_PACKAGES",
    "SandboxBackend",
    "SandboxBridgeModule",
    "SandboxConfig",
    "SandboxFileInfo",
    "SandboxProgressEvent",
    "SandboxSessionManager",
    "SandboxState",
    "SlideEditabilityStats",
    "apply_native_gradients_to_pptx",
    "build_ooxml_grad_fill_xml",
    "build_sandbox_instructions",
    "css_angle_to_ooxml_ang",
    "detect_recovery_hint",
    "inspect_pptx_editability",
    "make_sandbox_name",
    "parse_css_linear_gradient",
    "render_policy_yaml",
    "validate_sandbox_subpath",
]
