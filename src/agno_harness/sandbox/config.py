"""Configuration models for the ``agno_harness.sandbox`` subsystem."""

from __future__ import annotations

import ipaddress
import posixpath
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_SLIM_IMAGE = "ghcr.io/brikerman/agno-harness-sandbox:slim"
DEFAULT_ANALYTICS_IMAGE = "ghcr.io/brikerman/agno-harness-sandbox:latest"
DEFAULT_OFFICE_IMAGE = "ghcr.io/brikerman/agno-harness-sandbox:office"

SLIM_PREINSTALLED_PACKAGES: tuple[str, ...] = (
    "httpx",
    "requests",
    "tenacity",
    "beautifulsoup4",
    "lxml",
    "orjson",
    "python-dateutil",
    "charset-normalizer",
    "openpyxl",
    "tabulate",
    "pyyaml",
    "pydantic",
)

DEFAULT_PREINSTALLED_PACKAGES: tuple[str, ...] = (
    "httpx",
    "requests",
    "tenacity",
    "beautifulsoup4",
    "lxml",
    "duckdb",
    "pyarrow",
    "pandas",
    "numpy",
    "orjson",
    "python-dateutil",
    "charset-normalizer",
    "openpyxl",
    "tabulate",
    "pyyaml",
    "pydantic",
    "matplotlib",
    "pillow",
    "scipy",
)

OFFICE_EXTRA_PACKAGES: tuple[str, ...] = (
    "python-pptx",
    "playwright",
    "markitdown",
    "pdfplumber",
    "pptxgenjs",
)

OFFICE_PREINSTALLED_PACKAGES: tuple[str, ...] = (
    *DEFAULT_PREINSTALLED_PACKAGES,
    *OFFICE_EXTRA_PACKAGES,
)

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _validate_endpoint_host(raw: str) -> str:
    """Validate an endpoint hostname (exact domain or leading ``*.example.com``)."""
    host = raw.strip().lower()
    if not host:
        raise ValueError("Endpoint host must not be empty.")
    if host == "*" or host == "*.*":
        raise ValueError("Global wildcard '*' is not allowed in endpoint rules.")
    if any(ch in host for ch in ("/", ":", " ", "\t", "\n", "\r", "\\", "\x00")):
        raise ValueError(
            f"Endpoint host {raw!r} must be a bare hostname without scheme, port, or path."
        )

    wildcard = False
    domain = host
    if host.startswith("*."):
        wildcard = True
        domain = host[2:]
    if "*" in domain:
        raise ValueError(
            f"Endpoint host {raw!r} contains an invalid wildcard; only a single leading '*.' is permitted."
        )

    if len(domain) > 253 or domain.startswith(".") or domain.endswith("."):
        raise ValueError(f"Endpoint host {raw!r} is not a valid domain name.")

    # Reject IP literals (IPv4 or IPv6)
    bare_ip = domain.strip("[]")
    try:
        ipaddress.ip_address(bare_ip)
    except ValueError:
        pass
    else:
        raise ValueError(f"Endpoint host {raw!r} must be a domain name, not an IP address.")

    labels = domain.split(".")
    if len(labels) < 2:
        raise ValueError(
            f"Endpoint host {raw!r} must include at least two domain labels (e.g. 'api.example.com')."
        )
    if wildcard and len(labels) < 2:
        raise ValueError(
            f"Wildcard host {raw!r} must specify a domain and TLD (e.g. '*.example.com')."
        )
    if all(label.isdigit() for label in labels):
        raise ValueError(f"Endpoint host {raw!r} must be a domain name, not a numeric address.")
    if not all(_HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise ValueError(f"Endpoint host {raw!r} contains invalid hostname labels.")

    return f"*.{domain}" if wildcard else domain


def _normalize_abs_posix(raw: str, *, field_name: str) -> str:
    value = raw.strip()
    if not value or "\x00" in value or "\\" in value:
        raise ValueError(f"{field_name} must be a valid absolute POSIX path: {raw!r}")
    if not value.startswith("/"):
        raise ValueError(f"{field_name} must be an absolute POSIX path starting with '/': {raw!r}")
    if ".." in value.split("/"):
        raise ValueError(f"{field_name} must not contain '..' segments: {raw!r}")
    normalized = posixpath.normpath(value)
    if normalized != "/":
        normalized = normalized.rstrip("/")
    return normalized


class EndpointRule(BaseModel):
    """One allowed network endpoint for ``scoped-egress`` sandboxes."""

    model_config = ConfigDict(extra="forbid")

    host: str
    port: int = Field(default=443, ge=1, le=65535)
    protocol: str = "rest"
    access: Literal["read-only", "full"] = "read-only"
    enforcement: Literal["enforce", "audit"] = "enforce"

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _validate_endpoint_host(value)

    @field_validator("protocol")
    @classmethod
    def _check_protocol(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("Endpoint protocol must not be empty.")
        return cleaned


class SandboxConfig(BaseModel):
    """Configuration for an isolated Python analytics sandbox.

    Defaults to fail-closed ``compute-only`` mode with no outbound network access.
    Switch ``mode="scoped-egress"`` to attach credential providers, explicit
    endpoint allowlists, or dynamic read-only egress updates.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["compute-only", "scoped-egress"] = "compute-only"
    image: str = DEFAULT_ANALYTICS_IMAGE
    python_bin: str = "/opt/analytics-venv/bin/python"
    workspace: str = "default"
    namespace: str = "ah"
    cpu: str | None = "2"
    memory: str | None = "2Gi"
    exec_timeout_seconds: int = Field(default=120, ge=1)
    max_output_bytes: int = Field(default=32_768, ge=256)
    read_only_paths: list[str] = Field(
        default_factory=lambda: [
            "/usr",
            "/lib",
            "/etc",
            "/bin",
            "/proc",
            "/sys/fs/cgroup",
            "/opt/analytics-venv",
            "/dev",
        ]
    )
    read_write_paths: list[str] = Field(
        default_factory=lambda: ["/tmp", "/sandbox", "/dev/null", "/dev/shm"]
    )
    providers: list[str] = Field(default_factory=list)
    allowed_endpoints: list[EndpointRule] = Field(default_factory=list)
    allow_dynamic_egress: Literal["off", "hitl", "auto"] = "off"
    idle_stop_seconds: int = Field(default=900, ge=0)
    heartbeat_interval_seconds: int = Field(default=12, ge=1)
    data_dir: str = "/sandbox/data"
    outputs_dir: str = "/sandbox/outputs"
    preinstalled_packages: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PREINSTALLED_PACKAGES)
    )
    binaries: list[str] = Field(
        default_factory=lambda: [
            "/opt/analytics-venv/bin/python",
            "/usr/bin/python3.12",
            "/usr/bin/python3",
        ]
    )

    @field_validator("data_dir")
    @classmethod
    def _check_data_dir(cls, value: str) -> str:
        return _normalize_abs_posix(value, field_name="data_dir")

    @field_validator("outputs_dir")
    @classmethod
    def _check_outputs_dir(cls, value: str) -> str:
        return _normalize_abs_posix(value, field_name="outputs_dir")

    @field_validator("python_bin")
    @classmethod
    def _check_python_bin(cls, value: str) -> str:
        return _normalize_abs_posix(value, field_name="python_bin")

    @model_validator(mode="after")
    def _enforce_compute_only_fail_closed(self) -> SandboxConfig:
        if self.mode == "compute-only":
            violations: list[str] = []
            if self.providers:
                violations.append("providers must be empty")
            if self.allowed_endpoints:
                violations.append("allowed_endpoints must be empty")
            if self.allow_dynamic_egress != "off":
                violations.append("allow_dynamic_egress must be 'off'")
            if violations:
                joined = "; ".join(violations)
                raise ValueError(
                    f"SandboxConfig in 'compute-only' mode forbids network egress ({joined}). "
                    "Set mode='scoped-egress' to enable providers, allowed_endpoints, or dynamic egress."
                )
        return self

    @classmethod
    def slim_preset(cls, **overrides: Any) -> SandboxConfig:
        """Return a lean ``SandboxConfig`` targeting the ``:slim`` image."""
        defaults: dict[str, Any] = {
            "image": DEFAULT_SLIM_IMAGE,
            "preinstalled_packages": list(SLIM_PREINSTALLED_PACKAGES),
        }
        defaults.update(overrides)
        return cls(**defaults)

    @classmethod
    def office_preset(cls, **overrides: Any) -> SandboxConfig:
        """Return an ``:office`` preset with LibreOffice, Chromium, Node.js, and PPTX tools."""
        defaults: dict[str, Any] = {
            "image": DEFAULT_OFFICE_IMAGE,
            "cpu": "4",
            "memory": "4Gi",
            "read_only_paths": [
                "/usr",
                "/lib",
                "/etc",
                "/bin",
                "/proc",
                "/sys/fs/cgroup",
                "/opt/analytics-venv",
                "/dev",
                "/var",
            ],
            "binaries": [
                "/opt/analytics-venv/bin/python",
                "/usr/bin/python3.12",
                "/usr/bin/python3",
                "/usr/bin/node",
            ],
            "preinstalled_packages": list(OFFICE_PREINSTALLED_PACKAGES),
        }
        defaults.update(overrides)
        return cls(**defaults)


__all__ = [
    "DEFAULT_ANALYTICS_IMAGE",
    "DEFAULT_OFFICE_IMAGE",
    "DEFAULT_PREINSTALLED_PACKAGES",
    "DEFAULT_SLIM_IMAGE",
    "OFFICE_EXTRA_PACKAGES",
    "OFFICE_PREINSTALLED_PACKAGES",
    "SLIM_PREINSTALLED_PACKAGES",
    "EndpointRule",
    "SandboxConfig",
]
