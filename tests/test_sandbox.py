"""Comprehensive unit tests for ``agno_harness.sandbox``."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import stat
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote, quote_plus

import pytest
import yaml
from ag_ui.core import CustomEvent
from pydantic import ValidationError

from agno_harness import AgentRuntime
from agno_harness.runtime.module import ModuleRegistry
from agno_harness.runtime.scope import bind_scope
from agno_harness.runtime.sidechannel import SideChannel, bind_channel
from agno_harness.runtime.translator import make_run_scope
from agno_harness.sandbox import (
    DEFAULT_ANALYTICS_IMAGE,
    DEFAULT_OFFICE_IMAGE,
    DEFAULT_PREINSTALLED_PACKAGES,
    DEFAULT_SLIM_IMAGE,
    EVENT_SANDBOX_ARTIFACT_EXPORTED,
    EVENT_SANDBOX_EGRESS_UPDATED,
    EVENT_SANDBOX_EXEC_FINISHED,
    EVENT_SANDBOX_EXEC_HEARTBEAT,
    EVENT_SANDBOX_EXEC_STARTED,
    MAX_INLINE_CODE_BYTES,
    MAX_SANDBOX_NAME_LENGTH,
    OFFICE_EXTRA_PACKAGES,
    SLIM_PREINSTALLED_PACKAGES,
    DynamicEgressPolicy,
    EgressGuard,
    EndpointAccess,
    EndpointEnforcement,
    EndpointRule,
    ExecResult,
    HeartbeatCallback,
    OpenShellBackend,
    OpenShellSandboxToolkit,
    PreflightReport,
    SandboxBridgeModule,
    SandboxConfig,
    SandboxFileInfo,
    SandboxMode,
    SandboxProgressEvent,
    SandboxSessionManager,
    SandboxState,
    SecretRedactor,
    WorkspaceSyncMode,
    build_sandbox_instructions,
    detect_recovery_hint,
    make_sandbox_name,
    render_policy_yaml,
    validate_sandbox_subpath,
)

from .conftest import FakeAgent, run_completed

# ── Fake backend for deterministic lifecycle & toolkit testing ────────────


class FakeSandboxBackend:
    """In-memory ``SandboxBackend`` recording calls and virtual files."""

    def __init__(self) -> None:
        self.states: dict[str, SandboxState] = {}
        self.files: dict[str, dict[str, bytes]] = {}
        self.symlinks: dict[str, dict[str, str]] = {}
        self.egress_added: list[tuple[str, str, int, str, tuple[str, ...]]] = []
        self.calls: list[tuple[str, Any]] = []
        self.create_delay: float = 0.0
        self.next_exec_result: ExecResult | None = None
        self.emit_heartbeats: list[tuple[float, str]] = []

    async def preflight_check(self, config: SandboxConfig) -> PreflightReport:
        self.calls.append(("preflight_check", config.image))
        return PreflightReport(
            ok=True,
            cli_version="0.1.14",
            gateway_version="0.1.14",
            sdk_version="0.1.14",
            image_present=True,
        )

    async def get_state(self, name: str, *, workspace: str) -> SandboxState:
        self.calls.append(("get_state", (name, workspace)))
        return self.states.get(name, "missing")

    async def create_sandbox(self, name: str, config: SandboxConfig) -> None:
        self.calls.append(("create_sandbox", (name, config.workspace)))
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        self.states[name] = "running"
        self.files.setdefault(name, {})

    async def start_sandbox(self, name: str, *, workspace: str) -> None:
        self.calls.append(("start_sandbox", (name, workspace)))
        self.states[name] = "running"

    async def stop_sandbox(self, name: str, *, workspace: str) -> None:
        self.calls.append(("stop_sandbox", (name, workspace)))
        self.states[name] = "stopped"

    async def delete_sandbox(self, name: str, *, workspace: str) -> None:
        self.calls.append(("delete_sandbox", (name, workspace)))
        self.states.pop(name, None)
        self.files.pop(name, None)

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
    ) -> ExecResult:
        self.calls.append(("exec_python", (name, code, timeout_seconds)))
        if on_heartbeat is not None:
            for elapsed, status in self.emit_heartbeats:
                maybe = on_heartbeat(elapsed, status)
                if asyncio.iscoroutine(maybe):
                    await maybe
        if self.next_exec_result is not None:
            return self.next_exec_result
        return ExecResult(exit_code=0, stdout="ok\n", stderr="", elapsed_seconds=0.12)

    async def list_files(
        self,
        name: str,
        directory: str,
        *,
        workspace: str,
        python_bin: str,
    ) -> list[SandboxFileInfo]:
        self.calls.append(("list_files", (name, directory)))
        prefix = directory.rstrip("/") + "/"
        items = [
            SandboxFileInfo(
                path=p, size_bytes=len(content), modified_at="2026-01-01T00:00:00+00:00"
            )
            for p, content in sorted(self.files.get(name, {}).items())
            if p.startswith(prefix)
        ]
        return items

    async def ensure_directories(
        self,
        name: str,
        directories: Sequence[str],
        *,
        workspace: str,
        python_bin: str = "/usr/bin/python3",
    ) -> None:
        self.calls.append(("ensure_directories", (name, list(directories), workspace)))

    async def upload_file(
        self,
        name: str,
        local_path: Path,
        sandbox_path: str,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/data",
    ) -> str:
        target = validate_sandbox_subpath(sandbox_path, allowed_root)
        self.calls.append(("upload_file", (name, str(local_path), target)))
        self.files.setdefault(name, {})[target] = local_path.read_bytes()
        return target

    async def download_file(
        self,
        name: str,
        sandbox_path: str,
        local_path: Path,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/outputs",
    ) -> Path:
        source = validate_sandbox_subpath(sandbox_path, allowed_root)
        self.calls.append(("download_file", (name, source, str(local_path))))
        data = self.files.get(name, {}).get(source, b"")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(data)
        return local_path

    async def add_egress_endpoint(
        self,
        name: str,
        host: str,
        *,
        port: int = 443,
        workspace: str,
        binaries: Sequence[str] | None = None,
    ) -> None:
        bin_tuple = tuple(binaries or ())
        self.calls.append(("add_egress_endpoint", (name, host, port, workspace, bin_tuple)))
        self.egress_added.append((name, host, port, workspace, bin_tuple))


# ── 1. Config & EndpointRule validation ──────────────────────────────────


class TestSandboxConfig:
    def test_defaults_are_compute_only_and_fail_closed(self) -> None:
        cfg = SandboxConfig()
        assert cfg.mode == "compute-only"
        assert cfg.image == "ghcr.io/brikerman/agno-harness-sandbox:latest"
        assert cfg.python_bin == "/opt/analytics-venv/bin/python"
        assert cfg.providers == []
        assert cfg.allowed_endpoints == []
        assert cfg.allow_dynamic_egress == "off"
        assert "/proc" in cfg.read_only_paths
        assert "/sys/fs/cgroup" in cfg.read_only_paths
        assert "/dev" in cfg.read_only_paths
        assert "/dev/null" in cfg.read_write_paths
        assert "/dev/shm" in cfg.read_write_paths
        assert cfg.image == DEFAULT_ANALYTICS_IMAGE
        assert tuple(cfg.preinstalled_packages) == DEFAULT_PREINSTALLED_PACKAGES

    def test_slim_and_office_presets(self) -> None:
        slim = SandboxConfig.slim_preset(namespace="s1")
        assert slim.image == DEFAULT_SLIM_IMAGE
        assert slim.namespace == "s1"
        assert tuple(slim.preinstalled_packages) == SLIM_PREINSTALLED_PACKAGES
        assert "duckdb" not in slim.preinstalled_packages

        office = SandboxConfig.office_preset(exec_timeout_seconds=240)
        assert office.image == DEFAULT_OFFICE_IMAGE
        assert office.cpu == "4"
        assert office.memory == "4Gi"
        assert office.exec_timeout_seconds == 240
        assert "/var" in office.read_only_paths
        assert "/dev" in office.read_only_paths
        assert "/dev/null" in office.read_write_paths
        assert "/dev/shm" in office.read_write_paths
        assert "/usr/bin/node" in office.binaries
        assert "/usr/local/bin/node-bin" in office.binaries
        for pkg in OFFICE_EXTRA_PACKAGES:
            assert pkg in office.preinstalled_packages

    def test_compute_only_rejects_providers_endpoints_or_dynamic_egress(self) -> None:
        with pytest.raises(ValidationError, match="compute-only"):
            SandboxConfig(mode="compute-only", providers=["my-api"])

        with pytest.raises(ValidationError, match="compute-only"):
            SandboxConfig(
                mode="compute-only",
                allowed_endpoints=[EndpointRule(host="api.example.com")],
            )

        with pytest.raises(ValidationError, match="compute-only"):
            SandboxConfig(mode="compute-only", allow_dynamic_egress="hitl")

        with pytest.raises(ValidationError, match="compute-only"):
            SandboxConfig(mode="compute-only", allow_dynamic_egress="auto")

    def test_scoped_egress_accepts_rules_and_providers(self) -> None:
        cfg = SandboxConfig(
            mode="scoped-egress",
            providers=["analytics-api"],
            allowed_endpoints=[
                EndpointRule(host="API.Example.com", port=443, access="read-only"),
                EndpointRule(host="*.data.example.org", port=8443, access="full"),
            ],
            allow_dynamic_egress="hitl",
        )
        assert cfg.allowed_endpoints[0].host == "api.example.com"
        assert cfg.allowed_endpoints[1].host == "*.data.example.org"

    @pytest.mark.parametrize(
        "bad_host",
        [
            "",
            "*",
            "*.*",
            "*.com",
            "api.*.example.com",
            "https://api.example.com",
            "api.example.com/v1",
            "api.example.com:443",
            "localhost",
            "127.0.0.1",
            "0x7f.0.0.1",
            "0xa9.0xfe.0xa9.0xfe",
            "example.123",
            "::1",
            "[::1]",
            "-bad.example.com",
            "bad-.example.com",
            "example..com",
        ],
    )
    def test_endpoint_rule_rejects_invalid_and_wildcard_hosts(self, bad_host: str) -> None:
        with pytest.raises(ValidationError):
            EndpointRule(host=bad_host)

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            SandboxConfig.model_validate({"unknown_field": True})
        with pytest.raises(ValidationError):
            EndpointRule.model_validate({"host": "api.example.com", "extra_key": 1})

    def test_strenum_types_and_string_backwards_compatibility(self) -> None:
        import agno_harness

        # Lazy top-level exports work
        assert agno_harness.SandboxMode is SandboxMode
        assert agno_harness.DynamicEgressPolicy is DynamicEgressPolicy
        assert agno_harness.EndpointAccess is EndpointAccess
        assert agno_harness.EndpointEnforcement is EndpointEnforcement
        assert agno_harness.WorkspaceSyncMode is WorkspaceSyncMode

        # Enum construction and plain-string equality + JSON serialization
        cfg_enum = SandboxConfig(
            mode=SandboxMode.SCOPED_EGRESS,
            allow_dynamic_egress=DynamicEgressPolicy.HITL,
            allowed_endpoints=[
                EndpointRule(
                    host="api.example.com",
                    access=EndpointAccess.FULL,
                    enforcement=EndpointEnforcement.AUDIT,
                )
            ],
        )
        cfg_str = SandboxConfig(
            mode="scoped-egress",  # type: ignore[arg-type]
            allow_dynamic_egress="hitl",  # type: ignore[arg-type]
            allowed_endpoints=[
                EndpointRule(
                    host="api.example.com",
                    access="full",  # type: ignore[arg-type]
                    enforcement="audit",  # type: ignore[arg-type]
                )
            ],
        )
        assert cfg_enum == cfg_str
        assert cfg_str.mode is SandboxMode.SCOPED_EGRESS
        assert cfg_str.allow_dynamic_egress is DynamicEgressPolicy.HITL
        assert cfg_str.allowed_endpoints[0].access is EndpointAccess.FULL
        assert cfg_str.allowed_endpoints[0].enforcement is EndpointEnforcement.AUDIT
        assert cfg_enum.mode == "scoped-egress"
        dumped = json.loads(cfg_enum.model_dump_json())
        assert dumped["mode"] == "scoped-egress"
        assert dumped["allow_dynamic_egress"] == "hitl"
        assert dumped["allowed_endpoints"][0]["access"] == "full"
        assert dumped["allowed_endpoints"][0]["enforcement"] == "audit"
        assert WorkspaceSyncMode("read-write") is WorkspaceSyncMode.READ_WRITE


# ── 2. Naming & path traversal defense ───────────────────────────────────


class TestNamingAndPaths:
    def test_make_sandbox_name_deterministic_and_within_grpc_limit(self) -> None:
        name1 = make_sandbox_name("ah", "user@example.com", "very-long-thread-identifier-123456789")
        name2 = make_sandbox_name("ah", "user@example.com", "very-long-thread-identifier-123456789")
        assert name1 == name2
        assert name1.startswith("sb-")
        assert len(name1) == 15
        assert len(name1) <= MAX_SANDBOX_NAME_LENGTH
        assert all(ch in "0123456789abcdef-" for ch in name1[3:])

        # Boundary collision test
        assert make_sandbox_name("ah", "a:b", "c") != make_sandbox_name("ah", "a", "b:c")

    def test_validate_sandbox_subpath_valid_paths(self) -> None:
        assert (
            validate_sandbox_subpath("chart.png", "/sandbox/outputs")
            == "/sandbox/outputs/chart.png"
        )
        assert (
            validate_sandbox_subpath("/sandbox/outputs/sub/./chart.png", "/sandbox/outputs/")
            == "/sandbox/outputs/sub/chart.png"
        )
        assert (
            validate_sandbox_subpath("/sandbox/outputs", "/sandbox/outputs", allow_root=True)
            == "/sandbox/outputs"
        )

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "   ",
            "/sandbox/outputs",
            ".",
            "/etc/passwd",
            "/sandbox/data/secret.csv",
            "/sandbox/outputs/../data/secret.csv",
            "../data/secret.csv",
            "/sandbox/outputs_evil/file.png",
            "file\x00.png",
            "sub\\..\\secret.csv",
        ],
    )
    def test_validate_sandbox_subpath_blocks_escapes(self, bad_path: str) -> None:
        with pytest.raises(ValueError):
            validate_sandbox_subpath(bad_path, "/sandbox/outputs")


# ── 3. EgressGuard SSRF blocking ─────────────────────────────────────────


class TestEgressGuard:
    @pytest.mark.parametrize(
        "bad_host",
        [
            "",
            "127.0.0.1",
            "0x7f.0.0.1",
            "0xa9.0xfe.0xa9.0xfe",
            "example.123",
            "169.254.169.254",
            "::1",
            "*.example.com",
            "https://api.example.com",
            "api.example.com:443",
            "api.example.com/path",
            "localhost",
            "redis",
            "printer.local",
            "db.internal",
            "router.lan",
            "nas.home",
            "hr.corp",
            "1.0.0.127.in-addr.arpa",
        ],
    )
    async def test_blocks_invalid_and_internal_hostnames(self, bad_host: str) -> None:
        called = False

        async def _resolver(host: str, port: int) -> list[str]:
            nonlocal called
            called = True
            return ["93.184.216.34"]

        guard = EgressGuard(resolver=_resolver)
        with pytest.raises(ValueError):
            await guard.validate_host(bad_host)
        assert not called

    @pytest.mark.parametrize(
        "blocked_ips",
        [
            ["10.0.0.1"],
            ["172.16.5.4"],
            ["192.168.1.10"],
            ["127.0.0.1"],
            ["::1"],
            ["169.254.169.254"],
            ["fe80::1"],
            ["100.64.0.1"],
            ["100.127.255.254"],
            ["fc00::1"],
            ["224.0.0.1"],
            ["0.0.0.0"],
            ["::ffff:127.0.0.1"],
            ["::ffff:169.254.169.254"],
            # Mixed public + private must fail closed!
            ["93.184.216.34", "10.0.0.5"],
        ],
    )
    async def test_blocks_non_public_resolved_ips(self, blocked_ips: list[str]) -> None:
        async def _resolver(host: str, port: int) -> list[str]:
            return blocked_ips

        guard = EgressGuard(resolver=_resolver)
        with pytest.raises(ValueError):
            await guard.validate_host("rebind.example.com")

    async def test_allows_public_host_and_enforces_optional_allowlist(self) -> None:
        async def _resolver(host: str, port: int) -> list[str]:
            return ["140.82.121.6", "2606:50c0:8000::153"]

        guard = EgressGuard(resolver=_resolver)
        assert await guard.validate_host("API.GitHub.com") == "api.github.com"

        restricted = EgressGuard(
            allowed_domains=["*.github.com", "pypi.org"],
            resolver=_resolver,
        )
        assert await restricted.validate_host("api.github.com") == "api.github.com"
        assert await restricted.validate_host("pypi.org") == "pypi.org"
        with pytest.raises(ValueError, match="allowed_domains"):
            await restricted.validate_host("example.com")


# ── 4. SandboxSessionManager lifecycle ───────────────────────────────────


class TestSandboxSessionManager:
    async def test_create_reuse_idle_stop_wake_and_cleanup(self, tmp_path: Path) -> None:
        now = 100.0
        backend = FakeSandboxBackend()
        cfg = SandboxConfig(idle_stop_seconds=60)
        mgr = SandboxSessionManager(cfg, backend, clock=lambda: now)

        scope = make_run_scope(thread_id="thread-42", run_id="r1", user_id="alice")
        with bind_scope(scope):
            name = await mgr.ensure_ready()
            assert name == make_sandbox_name("ah", "alice", "thread-42")
            assert backend.states[name] == "running"

            # Reuse does not re-create
            name_again = await mgr.ensure_ready()
            assert name_again == name
            assert [c[0] for c in backend.calls].count("create_sandbox") == 1

            # Stage local file into /sandbox/data
            csv_file = tmp_path / "sales.csv"
            csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
            staged = await mgr.stage_file(csv_file)
            assert staged == "/sandbox/data/sales.csv"
            assert backend.files[name]["/sandbox/data/sales.csv"] == b"a,b\n1,2\n"

            # Not idle yet
            now = 150.0
            assert await mgr.stop_idle_sandboxes() == []

            # Past idle_stop_seconds -> stops sandbox
            now = 170.0
            stopped = await mgr.stop_idle_sandboxes()
            assert stopped == [name]
            assert backend.states[name] == "stopped"

            # Next ensure_ready wakes the stopped sandbox via start_sandbox
            woke = await mgr.ensure_ready()
            assert woke == name
            assert backend.states[name] == "running"
            assert [c[0] for c in backend.calls].count("start_sandbox") == 1

            # Cleanup all deletes tracked sandboxes
            deleted = await mgr.cleanup_all()
            assert deleted == [name]
            assert name not in backend.states

    async def test_concurrent_ensure_ready_creates_only_once(self) -> None:
        backend = FakeSandboxBackend()
        backend.create_delay = 0.05
        mgr = SandboxSessionManager(SandboxConfig(), backend)

        names = await asyncio.gather(
            mgr.ensure_ready(user_id="u1", thread_id="t1"),
            mgr.ensure_ready(user_id="u1", thread_id="t1"),
            mgr.ensure_ready(user_id="u1", thread_id="t1"),
        )
        assert len(set(names)) == 1
        assert [c[0] for c in backend.calls].count("create_sandbox") == 1

    async def test_reaper_task_stops_idle_and_shuts_down(self) -> None:
        now = 10.0
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(idle_stop_seconds=5), backend, clock=lambda: now)
        name = await mgr.ensure_ready(user_id="u", thread_id="t")

        now = 20.0
        task = mgr.start_reaper(interval_seconds=0.02)
        await asyncio.sleep(0.06)
        await mgr.stop_reaper()
        assert task.done()
        assert backend.states[name] == "stopped"

    async def test_active_sandbox_is_protected_from_idle_reaper(self) -> None:
        now = 10.0
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(idle_stop_seconds=5), backend, clock=lambda: now)
        name = await mgr.ensure_ready(user_id="u", thread_id="t")

        with mgr.mark_active(name):
            assert mgr.is_active(name) is True
            now = 50.0
            assert await mgr.stop_idle_sandboxes() == []
            assert backend.states[name] == "running"

        assert mgr.is_active(name) is False
        now = 60.0
        assert await mgr.stop_idle_sandboxes() == [name]
        assert backend.states[name] == "stopped"


# ── 5. OpenShellSandboxToolkit & SandboxBridgeModule ─────────────────────


class TestToolkitAndBridgeModule:
    async def test_run_python_in_sandbox_emits_progress_and_returns_hints(self) -> None:
        backend = FakeSandboxBackend()
        backend.emit_heartbeats = [(12.0, "running (12s elapsed)")]
        backend.next_exec_result = ExecResult(
            exit_code=124,
            stdout="partial",
            stderr="timeout",
            elapsed_seconds=120.0,
            truncated=True,
            recovery_hint="Narrow the date range.",
        )
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        toolkit = OpenShellSandboxToolkit(mgr)

        # Strictly minimal LLM tool surface: only run_python_in_sandbox and export_artifact
        assert "stage_file" not in toolkit.functions
        assert "stage_file" not in toolkit.async_functions
        assert "run_python" not in toolkit.functions
        assert "run_python" not in toolkit.async_functions
        assert not hasattr(toolkit, "list_sandbox_files")
        assert set(toolkit.async_functions) == {
            "run_python_in_sandbox",
            "export_artifact",
        }

        channel = SideChannel()
        scope = make_run_scope(thread_id="t1", run_id="r1", user_id="u1")
        with bind_scope(scope), bind_channel(channel):
            raw = await toolkit.run_python_in_sandbox("print(1)", purpose="Compute rollup")

        parsed = json.loads(raw)
        assert parsed["status"] == "error"
        assert parsed["exit_code"] == 124
        assert parsed["truncated"] is True
        assert parsed["recovery_hint"] == "Narrow the date range."

        items = channel.drain_nowait()
        assert [it.event_name for it in items] == [
            EVENT_SANDBOX_EXEC_STARTED,
            EVENT_SANDBOX_EXEC_HEARTBEAT,
            EVENT_SANDBOX_EXEC_FINISHED,
        ]

        # Feed side-channel items through SandboxBridgeModule
        module = SandboxBridgeModule()
        emitted: list[CustomEvent] = []
        for it in items:
            assert module.claims_item(it)
            async for ev in module.stage_item(it, scope, convert=lambda _c, _s: iter(())):
                assert isinstance(ev, CustomEvent)
                emitted.append(ev)

        assert [ev.name for ev in emitted] == [
            EVENT_SANDBOX_EXEC_STARTED,
            EVENT_SANDBOX_EXEC_HEARTBEAT,
            EVENT_SANDBOX_EXEC_FINISHED,
        ]
        assert module.data(scope)["counts"]["exec_started"] == 1
        assert module.data(scope)["counts"]["exec_heartbeats"] == 1
        assert module.data(scope)["counts"]["exec_finished"] == 1

    async def test_bridge_module_closes_interrupted_exec_and_registers_cleanly(self) -> None:
        runtime = AgentRuntime(agent=FakeAgent([run_completed()]))
        module = SandboxBridgeModule()
        runtime.register_module(module)
        assert any(m.name == "sandbox" for m in runtime.modules)
        assert ModuleRegistry([module]).owner_of("sandbox.exec.started") is module

        scope = make_run_scope(thread_id="t2", run_id="r2")
        started = SandboxProgressEvent(
            event_name=EVENT_SANDBOX_EXEC_STARTED,
            payload={"execId": "exec-abc", "sandbox": "sb-1234567890ab", "purpose": "long run"},
        )
        _ = [e async for e in module.stage_item(started, scope, convert=lambda _c, _s: iter(()))]
        closing = [e async for e in module.on_run_finish(scope, error=True)]
        assert len(closing) == 1
        assert isinstance(closing[0], CustomEvent)
        assert closing[0].name == EVENT_SANDBOX_EXEC_FINISHED
        assert closing[0].value["execId"] == "exec-abc"
        assert closing[0].value["interrupted"] is True

    async def test_list_and_export_artifact_enforce_outputs_boundary(self, tmp_path: Path) -> None:
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        toolkit = OpenShellSandboxToolkit(mgr, artifact_root_dir=tmp_path)

        scope = make_run_scope(thread_id="t3", run_id="r3", user_id="u3")
        channel = SideChannel()
        with bind_scope(scope), bind_channel(channel):
            src_csv = tmp_path / "raw.csv"
            src_csv.write_text("x\n1\n", encoding="utf-8")
            staged = await toolkit.stage_file(src_csv)
            assert staged == "/sandbox/data/raw.csv"

            sb_name = mgr.sandbox_name()
            backend.files[sb_name]["/sandbox/outputs/report.png"] = b"\x89PNG\r\n\x1a\n"

            data_entries = await backend.list_files(
                sb_name, mgr.config.data_dir, workspace="default", python_bin="/usr/bin/python3"
            )
            out_entries = await backend.list_files(
                sb_name, mgr.config.outputs_dir, workspace="default", python_bin="/usr/bin/python3"
            )
            assert len(data_entries) == 1
            assert len(out_entries) == 1

            # Blocked: trying to export from /sandbox/data or traversal
            err_data = json.loads(await toolkit.export_artifact("/sandbox/data/raw.csv"))
            assert err_data["status"] == "error"
            err_trav = json.loads(await toolkit.export_artifact("../data/raw.csv"))
            assert err_trav["status"] == "error"
            err_name = json.loads(
                await toolkit.export_artifact("/sandbox/outputs/report.png", filename="../evil.png")
            )
            assert err_name["status"] == "error"
            err_null = json.loads(
                await toolkit.export_artifact(
                    "/sandbox/outputs/report.png", filename="evil\x00.png"
                )
            )
            assert err_null["status"] == "error"

            # Allowed: export from /sandbox/outputs
            ok = json.loads(await toolkit.export_artifact("/sandbox/outputs/report.png"))
            assert ok["status"] == "success"
            assert (tmp_path / "report.png").read_bytes() == b"\x89PNG\r\n\x1a\n"

        exported_events = channel.drain_nowait()
        assert len(exported_events) == 1
        assert exported_events[0].event_name == EVENT_SANDBOX_ARTIFACT_EXPORTED
        assert exported_events[0].payload["filename"] == "report.png"

    async def test_request_egress_domain_modes_hitl_auto_off(self) -> None:
        backend = FakeSandboxBackend()

        # off -> not registered
        cfg_off = SandboxConfig(mode="scoped-egress", allow_dynamic_egress="off")
        tk_off = OpenShellSandboxToolkit(SandboxSessionManager(cfg_off, backend))
        assert "request_egress_domain" not in tk_off.async_functions

        # hitl -> registered with requires_confirmation=True and no spurious Agno warning
        cfg_hitl = SandboxConfig(mode="scoped-egress", allow_dynamic_egress="hitl")
        tk_hitl = OpenShellSandboxToolkit(
            SandboxSessionManager(cfg_hitl, backend),
            instructions="",
            timeout=45,
        )
        assert "request_egress_domain" in tk_hitl.async_functions
        assert tk_hitl.async_functions["request_egress_domain"].requires_confirmation is True
        assert tk_hitl.instructions == ""
        assert tk_hitl.timeout == 45

        # auto -> registered with requires_confirmation=False
        async def _resolver(host: str, port: int) -> list[str]:
            if host == "public.example.com":
                return ["93.184.216.34"]
            return ["169.254.169.254"]

        cfg_auto = SandboxConfig(mode="scoped-egress", allow_dynamic_egress="auto")
        tk_auto = OpenShellSandboxToolkit(
            SandboxSessionManager(cfg_auto, backend),
            egress_guard=EgressGuard(resolver=_resolver),
        )
        assert "request_egress_domain" in tk_auto.async_functions
        assert tk_auto.async_functions["request_egress_domain"].requires_confirmation is False

        channel = SideChannel()
        with bind_channel(channel):
            blocked = json.loads(
                await tk_auto.request_egress_domain("metadata.example.com", "should fail")
            )
            assert blocked["status"] == "error"
            assert backend.egress_added == []

            allowed = json.loads(
                await tk_auto.request_egress_domain("public.example.com", "fetch docs")
            )
            assert allowed["status"] == "success"
            assert len(backend.egress_added) == 1
            assert backend.egress_added[0][1:3] == ("public.example.com", 443)
            assert backend.egress_added[0][4] == tuple(cfg_auto.binaries)

        events = channel.drain_nowait()
        assert len(events) == 1
        assert events[0].event_name == EVENT_SANDBOX_EGRESS_UPDATED
        assert events[0].payload["host"] == "public.example.com"

    async def test_workspace_sync_fail_closed_and_missing_dir_graceful(
        self, tmp_path: Path
    ) -> None:
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)

        with pytest.raises(ValueError, match="host_workspace_dir"):
            OpenShellSandboxToolkit(mgr, workspace_sync=WorkspaceSyncMode.READ_ONLY)

        with pytest.raises(ValueError, match="host_workspace_dir"):
            OpenShellSandboxToolkit(mgr, workspace_sync="read-write")

        # Non-existent host_workspace_dir must not crash sync-IN
        missing_dir = tmp_path / "does-not-exist-yet"
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=missing_dir,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
        )
        res = json.loads(await tk.run_python_in_sandbox("print(1)", purpose="smoke"))
        assert res["status"] == "success"
        assert not any(c[0] == "upload_file" for c in backend.calls)

    async def test_workspace_sync_incremental_filtering_and_recreation_reset(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "notes.md").write_text("hello", encoding="utf-8")
        (ws / ".env.example").write_text("API_KEY=placeholder\n", encoding="utf-8")
        (ws / ".env.sample").write_text("SAMPLE=1\n", encoding="utf-8")

        # Secrets and junk directories that MUST be excluded
        (ws / ".env").write_text("SECRET=123\n", encoding="utf-8")
        (ws / ".env.local").write_text("SECRET=456\n", encoding="utf-8")
        (ws / "private.pem").write_text("PRIVATE KEY", encoding="utf-8")
        (ws / "server.key").write_text("KEY", encoding="utf-8")
        (ws / "id_rsa").write_text("SSH", encoding="utf-8")
        (ws / "id_ed25519.pub").write_text("SSH", encoding="utf-8")
        (ws / "credentials.json").write_text("{}", encoding="utf-8")
        (ws / ".npmrc").write_text("//token", encoding="utf-8")
        for junk_dir in (".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"):
            d = ws / junk_dir
            d.mkdir()
            (d / "ignored.txt").write_text("junk", encoding="utf-8")

        # Symlinks (both external and internal bypass like notes_link.txt -> .env) MUST be blocked
        outside = tmp_path / "outside_secret.txt"
        outside.write_text("top-secret", encoding="utf-8")
        (ws / "escape_link.txt").symlink_to(outside)
        (ws / "internal_env_link.txt").symlink_to(ws / ".env")

        # Oversized file MUST be skipped
        (ws / "huge.bin").write_bytes(b"x" * 2048)

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_max_file_bytes=512,
        )

        # First run_python_in_sandbox uploads only allowed files and reports synced_workspace_files
        r1 = json.loads(await tk.run_python_in_sandbox("print(1)", purpose="first"))
        sb_name = mgr.sandbox_name()
        uploaded_paths = sorted(backend.files[sb_name])
        assert uploaded_paths == [
            "/sandbox/workspace/.env.example",
            "/sandbox/workspace/.env.sample",
            "/sandbox/workspace/notes.md",
        ]
        assert r1["synced_workspace_files"] == uploaded_paths
        upload_count_1 = sum(1 for c in backend.calls if c[0] == "upload_file")
        assert upload_count_1 == 3

        # Second run_python_in_sandbox with no changes performs ZERO uploads and omits synced_workspace_files
        r2 = json.loads(await tk.run_python_in_sandbox("print(2)", purpose="second"))
        assert "synced_workspace_files" not in r2
        assert sum(1 for c in backend.calls if c[0] == "upload_file") == 3

        # Mid-session nested subdirectory file added by user / another tool appears on next run_python_in_sandbox
        nested = ws / "reports" / "2026"
        nested.mkdir(parents=True)
        (nested / "q4.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        r3 = json.loads(await tk.run_python_in_sandbox("print(3)", purpose="nested"))
        assert r3["synced_workspace_files"] == ["/sandbox/workspace/reports/2026/q4.csv"]
        assert any(
            c[0] == "ensure_directories" and "/sandbox/workspace/reports/2026" in c[1][1]
            for c in backend.calls
        )
        assert sum(1 for c in backend.calls if c[0] == "upload_file") == 4
        assert "/sandbox/workspace/reports/2026/q4.csv" in backend.files[sb_name]

        # External sandbox deletion + recreation bumps generation and re-syncs all workspace files
        backend.states.pop(sb_name)
        backend.files.pop(sb_name)
        r4 = json.loads(
            await tk.run_python_in_sandbox("print(4)", purpose="after-external-recreate")
        )
        assert len(r4["synced_workspace_files"]) == 4
        assert sum(1 for c in backend.calls if c[0] == "upload_file") == 8

        # Synced files list in run_python_in_sandbox JSON is capped at 20 with total count reported
        many_dir = ws / "bulk"
        many_dir.mkdir()
        for i in range(25):
            (many_dir / f"f{i:02d}.txt").write_text("v", encoding="utf-8")
        r5 = json.loads(await tk.run_python_in_sandbox("print(5)", purpose="bulk"))
        assert len(r5["synced_workspace_files"]) == 20
        assert r5["synced_workspace_files_total"] == 25

    async def test_workspace_sync_read_write_syncs_outputs_without_loopback(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "input.txt").write_text("raw", encoding="utf-8")
        # Pre-existing host outputs/ dir must NOT be synced into /sandbox/workspace/outputs/
        (ws / "outputs").mkdir()
        (ws / "outputs" / "old_host_output.txt").write_text("old", encoding="utf-8")

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
        )

        # Simulate sandbox script writing to /sandbox/outputs/sub/chart.txt
        orig_exec = backend.exec_python

        async def _exec_and_write(name: str, code: str, **kwargs: Any) -> ExecResult:
            res = await orig_exec(name, code, **kwargs)
            backend.files.setdefault(name, {})["/sandbox/outputs/sub/chart.txt"] = b"chart-v1"
            return res

        backend.exec_python = _exec_and_write  # type: ignore[method-assign]

        await tk.run_python_in_sandbox("print('gen')", purpose="generate output")
        sb_name = mgr.sandbox_name()
        assert "/sandbox/workspace/outputs/old_host_output.txt" not in backend.files[sb_name]
        assert (ws / "outputs" / "sub" / "chart.txt").read_bytes() == b"chart-v1"
        downloads_1 = sum(1 for c in backend.calls if c[0] == "download_file")
        assert downloads_1 == 1

        # Running again without changing sandbox output does not re-download and does not sync-IN outputs/
        await tk.run_python_in_sandbox("print('noop')", purpose="second")
        assert sum(1 for c in backend.calls if c[0] == "download_file") == 1
        assert "/sandbox/workspace/outputs/sub/chart.txt" not in backend.files[sb_name]

    async def test_workspace_allow_dotenv_and_sync_out_hardening(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws_dotenv"
        ws.mkdir()
        (ws / ".env").write_text("READONLY_API_KEY=abc\n", encoding="utf-8")
        (ws / ".env.local").write_text("MODE=dev\n", encoding="utf-8")
        (ws / "private.pem").write_text("PRIVATE", encoding="utf-8")
        (ws / "id_rsa").write_text("SSH", encoding="utf-8")
        (ws / "link_to_env.txt").symlink_to(ws / ".env")

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
            workspace_allow_dotenv=True,
            workspace_max_file_bytes=64,
            workspace_max_total_bytes=100,
        )

        # Oversized and total-capped outputs must be skipped during sync-OUT
        orig_exec = backend.exec_python

        async def _exec_and_emit(name: str, code: str, **kwargs: Any) -> ExecResult:
            res = await orig_exec(name, code, **kwargs)
            backend.files.setdefault(name, {})["/sandbox/outputs/small1.txt"] = b"a" * 50
            backend.files[name]["/sandbox/outputs/small2.txt"] = b"b" * 60  # exceeds 100 total
            backend.files[name]["/sandbox/outputs/huge.bin"] = b"c" * 80  # exceeds 64 per-file
            return res

        backend.exec_python = _exec_and_emit  # type: ignore[method-assign]

        res = json.loads(await tk.run_python_in_sandbox("print('ok')", purpose="dotenv-and-caps"))
        assert res["status"] == "success"
        sb_name = mgr.sandbox_name()
        assert "/sandbox/workspace/.env" in backend.files[sb_name]
        assert "/sandbox/workspace/.env.local" in backend.files[sb_name]
        assert "/sandbox/workspace/private.pem" not in backend.files[sb_name]
        assert "/sandbox/workspace/id_rsa" not in backend.files[sb_name]
        assert "/sandbox/workspace/link_to_env.txt" not in backend.files[sb_name]

        assert (ws / "outputs" / "small1.txt").read_bytes() == b"a" * 50
        assert not (ws / "outputs" / "small2.txt").exists()
        assert not (ws / "outputs" / "huge.bin").exists()

        # Host outputs/ symlink must be refused cleanly
        ws_sym = tmp_path / "ws_sym"
        ws_sym.mkdir()
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        (ws_sym / "outputs").symlink_to(outside_dir)

        tk_sym = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws_sym,
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
        )
        await tk_sym.run_python_in_sandbox("print('sym')", purpose="symlink-outputs")
        assert list(outside_dir.iterdir()) == []

        # Sync-OUT exception must not discard a successful ExecResult
        async def _boom(*args: Any, **kwargs: Any) -> list[Path]:
            raise RuntimeError("disk full")

        with patch.object(tk, "_sync_workspace_out", side_effect=_boom):
            isolated = json.loads(await tk.run_python_in_sandbox("print('ok')", purpose="sync-err"))
        assert isolated["status"] == "success"
        assert isolated["exit_code"] == 0
        assert "disk full" in isolated["workspace_sync_error"]


# ── 6. OpenShellBackend policy YAML, CLI args, stream exec, lifecycle ────


class TestOpenShellBackend:
    def test_render_policy_yaml_compute_only_and_scoped_egress(self) -> None:
        compute_yaml = render_policy_yaml(SandboxConfig())
        parsed_compute = yaml.safe_load(compute_yaml)
        assert parsed_compute["version"] == 1
        assert parsed_compute["network_policies"] == {}
        assert "/opt/analytics-venv" in parsed_compute["filesystem_policy"]["read_only"]
        assert "/sandbox" in parsed_compute["filesystem_policy"]["read_write"]

        scoped_cfg = SandboxConfig(
            mode="scoped-egress",
            allowed_endpoints=[
                EndpointRule(host="api.example.com", port=443, protocol="rest", access="read-only"),
            ],
        )
        scoped_yaml = render_policy_yaml(scoped_cfg)
        parsed_scoped = yaml.safe_load(scoped_yaml)
        rule = parsed_scoped["network_policies"]["scoped_egress"]
        assert rule["endpoints"][0]["host"] == "api.example.com"
        assert rule["endpoints"][0]["access"] == "read-only"
        assert "tls" not in rule["endpoints"][0]
        assert "tls: terminate" not in scoped_yaml
        assert any(b["path"] == "/opt/analytics-venv/bin/python" for b in rule["binaries"])

    def test_cli_arg_builders(self) -> None:
        backend = OpenShellBackend()
        cfg = SandboxConfig(
            mode="scoped-egress",
            workspace="prod-ws",
            cpu="4",
            memory="4Gi",
            providers=["analytics-api", "other-api"],
        )
        create_args = backend.build_create_cli_args(
            "sb-0123456789ab", cfg, Path("/tmp/policy.yaml")
        )
        assert create_args == [
            "openshell",
            "sandbox",
            "create",
            "--name",
            "sb-0123456789ab",
            "--workspace",
            "prod-ws",
            "--from",
            "ghcr.io/brikerman/agno-harness-sandbox:latest",
            "--cpu",
            "4",
            "--memory",
            "4Gi",
            "--provider",
            "analytics-api",
            "--provider",
            "other-api",
            "--policy",
            "/tmp/policy.yaml",
        ]

        update_args = backend.build_policy_update_cli_args(
            "sb-0123456789ab",
            "api.github.com",
            port=443,
            workspace="prod-ws",
            binaries=cfg.binaries,
        )
        assert update_args == [
            "openshell",
            "policy",
            "update",
            "sb-0123456789ab",
            "--workspace",
            "prod-ws",
            "--add-endpoint",
            "api.github.com:443:read-only:rest:enforce",
            "--binary",
            "/opt/analytics-venv/bin/python",
            "--binary",
            "/usr/bin/python3.12",
            "--binary",
            "/usr/bin/python3",
            "--wait",
        ]

    async def test_create_sandbox_with_cpu_memory_cleans_up_temp_policy(self) -> None:
        seen_policy_path: Path | None = None

        class _FakeClient:
            def __init__(self) -> None:
                self.waited: list[str] = []

            def wait_ready(
                self, name: str, *, workspace: str, timeout_seconds: float = 300.0
            ) -> None:
                self.waited.append(f"{workspace}/{name}")

        fake_client = _FakeClient()
        backend = OpenShellBackend(client=fake_client)

        async def _fake_run_cli(
            args: list[str], *, timeout_seconds: float | None = 120.0
        ) -> tuple[int, str, str]:
            nonlocal seen_policy_path
            idx = args.index("--policy") + 1
            seen_policy_path = Path(args[idx])
            assert seen_policy_path.is_file()
            return 0, "created", ""

        with patch("agno_harness.sandbox.openshell_backend._run_cli", side_effect=_fake_run_cli):
            await backend.create_sandbox("sb-abcdef012345", SandboxConfig(cpu="2", memory="2Gi"))

        assert seen_policy_path is not None
        assert not seen_policy_path.exists()
        assert fake_client.waited == ["default/sb-abcdef012345"]

    async def test_delete_sandbox_always_calls_wait_deleted(self) -> None:
        order: list[str] = []

        class _FakeClient:
            def delete(self, name: str, *, workspace: str, allow_missing: bool = False) -> None:
                order.append(f"delete:{workspace}/{name}:{allow_missing}")

            def wait_deleted(
                self, name: str, *, workspace: str, timeout_seconds: float = 60.0
            ) -> None:
                order.append(f"wait_deleted:{workspace}/{name}")

        backend = OpenShellBackend(client=_FakeClient())
        await backend.delete_sandbox("sb-abcdef012345", workspace="ws1")
        assert order == [
            "delete:ws1/sb-abcdef012345:True",
            "wait_deleted:ws1/sb-abcdef012345",
        ]

    async def test_exec_python_heartbeat_truncation_and_recovery_hints(self) -> None:
        @dataclass
        class _Chunk:
            stream: str
            data: bytes

        @dataclass
        class _Final:
            exit_code: int
            stdout: str = ""
            stderr: str = ""

        heartbeat_seen = threading.Event()

        class _FakeClient:
            def exec_stream(self, sandbox: str, command: list[str], **kwargs: Any):
                heartbeat_seen.wait(timeout=5.0)
                yield _Chunk("stdout", b"A" * 500)
                yield _Chunk("stderr", b"HTTP 429 Too Many Requests")
                yield _Final(exit_code=1)

        backend = OpenShellBackend(client=_FakeClient())
        heartbeats: list[tuple[float, str]] = []

        def _on_hb(elapsed: float, status: str) -> None:
            heartbeats.append((elapsed, status))
            heartbeat_seen.set()

        result = await backend.exec_python(
            "sb-abcdef012345",
            "print('hi')",
            workspace="default",
            python_bin="/opt/analytics-venv/bin/python",
            timeout_seconds=10,
            max_output_bytes=256,
            heartbeat_interval_seconds=0,
            on_heartbeat=_on_hb,
        )
        assert result.exit_code == 1
        assert result.truncated is True
        assert result.recovery_hint is not None
        assert "429" in result.recovery_hint
        assert len(heartbeats) >= 1

    async def test_backend_astral_unicode_and_lstat_list_files(self) -> None:
        seen_scripts: list[str] = []

        class _FakeClient:
            def exec_stream(self, sandbox: str, command: list[str], **kwargs: Any):
                seen_scripts.append(command[2])
                yield SimpleNamespace(exit_code=0, stdout="[]", stderr="")

        backend = OpenShellBackend(client=_FakeClient())
        astral_dir = "/sandbox/data/📊_report"
        await backend.list_files(
            "sb-abcdef012345",
            astral_dir,
            workspace="default",
            python_bin="/usr/bin/python3",
        )
        await backend.ensure_directories(
            "sb-abcdef012345",
            [astral_dir],
            workspace="default",
            python_bin="/usr/bin/python3",
        )
        assert "os.lstat" in seen_scripts[0]
        assert "S_ISREG" in seen_scripts[0]
        assert "\\ud83d" not in seen_scripts[0]
        assert "📊_report" in seen_scripts[0]
        assert "\\ud83d" not in seen_scripts[1]
        assert "📊_report" in seen_scripts[1]

    async def test_exec_python_auto_stages_scripts_over_24_kib(self) -> None:
        @dataclass
        class _Final:
            exit_code: int
            stdout: str = "ok\n"
            stderr: str = ""

        seen_commands: list[list[str]] = []

        class _FakeClient:
            def exec_stream(self, sandbox: str, command: list[str], **kwargs: Any):
                seen_commands.append(list(command))
                yield _Final(exit_code=0, stdout="ok\n", stderr="")

        backend = OpenShellBackend(client=_FakeClient())
        uploaded: list[tuple[Path, str, str]] = []

        async def _fake_upload(
            name: str,
            local_path: Path,
            sandbox_path: str,
            *,
            workspace: str,
            allowed_root: str = "/sandbox/data",
        ) -> str:
            assert local_path.is_file()
            uploaded.append((local_path, sandbox_path, allowed_root))
            return sandbox_path

        with patch.object(backend, "upload_file", side_effect=_fake_upload):
            # Small script runs inline directly via -c with zero uploads
            small_res = await backend.exec_python(
                "sb-abcdef012345",
                "print('small')",
                workspace="default",
                python_bin="/opt/analytics-venv/bin/python",
                timeout_seconds=10,
                max_output_bytes=4096,
            )
            assert small_res.exit_code == 0
            assert uploaded == []
            assert seen_commands[0][2] == "print('small')"

            # Large script (> 24 KiB) auto-uploads to /tmp and runs via runpy.run_path
            large_code = "# " + ("X" * (MAX_INLINE_CODE_BYTES + 2048)) + "\nprint('big')\n"
            big_res = await backend.exec_python(
                "sb-abcdef012345",
                large_code,
                workspace="default",
                python_bin="/opt/analytics-venv/bin/python",
                timeout_seconds=10,
                max_output_bytes=4096,
            )
            assert big_res.exit_code == 0
            assert len(uploaded) == 1
            local_tmp, remote_script, allowed_root = uploaded[0]
            assert allowed_root == "/tmp"
            assert remote_script.startswith("/tmp/_ah_exec_") and remote_script.endswith(".py")
            # Local temp file must be cleaned up
            assert not local_tmp.exists()
            bootstrap = seen_commands[1][2]
            assert len(bootstrap.encode("utf-8")) < 512
            assert "runpy.run_path" in bootstrap
            assert "os.unlink" in bootstrap
            assert remote_script in bootstrap

    def test_detect_recovery_hint_cases(self) -> None:
        hint_timeout = detect_recovery_hint(124, "", "", timed_out=True)
        assert hint_timeout is not None and "timed out" in hint_timeout.lower()

        hint_429 = detect_recovery_hint(1, "", "429 Too Many Requests")
        assert hint_429 is not None and "429" in hint_429

        hint_401 = detect_recovery_hint(1, "", "401 Unauthorized")
        assert hint_401 is not None and "401/403" in hint_401 and "US or EU" in hint_401

        assert detect_recovery_hint(0, "all good", "") is None

    async def test_preflight_check_reports_status(self) -> None:
        class _FakeClient:
            def health(self) -> Any:
                return SimpleNamespace(status=1, version="0.1.14")

        fake_openshell = SimpleNamespace(__version__="0.1.14")
        backend = OpenShellBackend(client=_FakeClient())

        cli_mock = AsyncMock(
            side_effect=[
                (0, "openshell 0.1.14", ""),
                (0, "[{}]", ""),
            ]
        )
        with (
            patch("agno_harness.sandbox.openshell_backend._run_cli", cli_mock),
            patch(
                "agno_harness.sandbox.openshell_backend._import_openshell",
                return_value=fake_openshell,
            ),
        ):
            report = await backend.preflight_check(SandboxConfig())

        assert report.ok is True
        assert report.cli_version == "openshell 0.1.14"
        assert report.sdk_version == "0.1.14"
        assert report.gateway_version == "0.1.14"
        assert report.image_present is True
        assert report.errors == []


# ── 7. Instructions & Dockerfile sanity ──────────────────────────────────


class TestInstructionsAndArtifacts:
    def test_instructions_cover_two_phase_sop_and_mode(self) -> None:
        compute_text = build_sandbox_instructions(SandboxConfig(mode="compute-only"))
        assert "compute-only" in compute_text
        assert "/sandbox/data" in compute_text
        assert "/sandbox/outputs" in compute_text
        assert "manifest.json" in compute_text
        assert "pd.to_datetime" in compute_text
        assert ".fetchall()" in compute_text
        assert ".rglob('*')" in compute_text
        assert "pip" in compute_text

        egress_text = build_sandbox_instructions(
            SandboxConfig(
                mode="scoped-egress",
                providers=["analytics-api"],
                allowed_endpoints=[EndpointRule(host="api.example.com")],
                allow_dynamic_egress="hitl",
            )
        )
        assert "scoped-egress" in egress_text
        assert "api.example.com:443" in egress_text
        assert "request_egress_domain" in egress_text
        assert "Office & Document Runtime" not in compute_text

        office_text = build_sandbox_instructions(
            SandboxConfig.office_preset(),
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
            workspace_sandbox_dir="/sandbox/workspace",
        )
        assert "Office & Document Runtime" in office_text
        assert "NODE_PATH=/usr/local/lib/node_modules" in office_text
        assert "/usr/local/share/pw-browsers" in office_text
        assert "Host Workspace Auto-Sync (`read-write`)" in office_text
        assert "/sandbox/workspace/" in office_text
        assert "synced_workspace_files" in office_text

    def test_dockerfile_three_tier_targets_and_workflow_matrix(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        dockerfile = (repo_root / "resources/templates/sandbox/Dockerfile").read_text(
            encoding="utf-8"
        )
        for pkg in DEFAULT_PREINSTALLED_PACKAGES:
            assert pkg in dockerfile, f"Missing {pkg!r} in Dockerfile"
        for pkg in ("python-pptx", "playwright", "markitdown", "pdfplumber"):
            assert pkg in dockerfile, f"Missing office package {pkg!r} in Dockerfile"

        assert "ghcr.io/astral-sh/uv:0.7" in dockerfile
        assert "node:22-bookworm-slim" in dockerfile
        assert "nvcr.io/nvidia/base/ubuntu:24.04" in dockerfile
        assert "AS slim-base" in dockerfile
        assert "AS analytics-base" in dockerfile
        assert "AS office-base" in dockerfile
        assert "AS slim" in dockerfile
        assert "AS analytics" in dockerfile
        assert "AS office" in dockerfile
        assert "FROM slim-base AS slim" in dockerfile
        assert "FROM analytics-base AS analytics" in dockerfile
        assert "FROM office-base AS office" in dockerfile
        assert "# syntax=" not in dockerfile
        assert "--no-seed" not in dockerfile
        assert "fonts-wqy-zenhei" in dockerfile
        assert "fonts-noto-cjk" in dockerfile
        assert "MPLBACKEND=Agg" in dockerfile
        assert "/opt/analytics-venv/PACKAGES.txt" in dockerfile
        assert "/usr/local/share/pw-browsers" in dockerfile
        assert "NODE_PATH=/usr/local/lib/node_modules" in dockerfile
        assert "pptxgenjs@^3.12.0" in dockerfile
        assert "sharp@^0.33.5" in dockerfile
        assert "/usr/local/share/agno-sandbox/pptx" not in dockerfile
        assert "libreoffice-impress" in dockerfile
        assert "poppler-utils" in dockerfile
        assert "ARG UV_DEFAULT_INDEX" in dockerfile
        assert "ARG NPM_REGISTRY" in dockerfile

        # Final runtime stages must not copy uv into the runtime images
        slim_runtime = dockerfile.split("AS slim\n", maxsplit=1)[1].split(
            "AS analytics-builder", 1
        )[0]
        assert "uv-bin" not in slim_runtime
        assert "/usr/local/bin/uv" not in slim_runtime

        office_builder = dockerfile.split("AS office-builder\n", maxsplit=1)[1].split(
            "AS office\n", 1
        )[0]
        assert "libatomic1" in office_builder
        assert "sitecustomize.py" in office_builder
        assert "_agno_sandbox_env.pth" in office_builder
        assert office_builder.index("libatomic1") < office_builder.index(
            "playwright install chromium-headless-shell"
        )

        office_runtime = dockerfile.split("AS office\n", maxsplit=1)[1]
        assert "uv-bin" not in office_runtime
        assert "/usr/local/bin/uv" not in office_runtime
        assert "npm install" not in office_runtime
        assert "/usr/local/bin/node-bin" in office_runtime
        assert 'export NODE_PATH="${NODE_PATH:-/usr/local/lib/node_modules}"' in office_runtime
        assert 'exec /usr/local/bin/node-bin "$@"' in office_runtime

        workflow = yaml.safe_load(
            (repo_root / ".github/workflows/sandbox-image.yml").read_text(encoding="utf-8")
        )
        assert workflow["permissions"] == {"contents": "read"}
        assert "concurrency" in workflow
        triggers = workflow.get("on") or workflow[True]
        assert triggers["workflow_dispatch"]["inputs"]["push"]["default"] is False
        assert ".github/workflows/sandbox-image.yml" in triggers["push"]["paths"]
        assert ".github/workflows/sandbox-image.yml" in triggers["pull_request"]["paths"]
        matrix_entries = workflow["jobs"]["build-and-push"]["strategy"]["matrix"]["include"]
        targets = [entry["target"] for entry in matrix_entries]
        assert targets == ["slim", "analytics", "office"]
        meta_step = next(
            s for s in workflow["jobs"]["build-and-push"]["steps"] if s.get("id") == "meta"
        )
        assert "latest=false" in meta_step["with"]["flavor"]


# ── 8. Security Hardening (P0.1 - P0.4, P1.1 - P1.2) ─────────────────────


class TestSandboxSecurityHardening:
    def test_p01_instructions_and_docstrings_security_hardening(self) -> None:
        compute_text = build_sandbox_instructions(SandboxConfig(mode=SandboxMode.COMPUTE_ONLY))
        assert "### Security & Secret Handling" in compute_text
        assert "offline computation" in compute_text.lower()
        assert "/proc/*/environ" in compute_text
        assert ".env" in compute_text
        assert "run_python_in_sandbox" in compute_text
        assert "`run_python`" not in compute_text

        egress_text = build_sandbox_instructions(
            SandboxConfig(
                mode=SandboxMode.SCOPED_EGRESS,
                allowed_endpoints=[EndpointRule(host="api.example.com")],
            )
        )
        assert "### Security & Secret Handling" in egress_text
        assert "os.environ" in egress_text
        assert "/proc/*/environ" in egress_text
        assert "base64" in egress_text.lower()
        assert "/sandbox/outputs" in egress_text

        # Workspace auto-sync bullet accurately reflects workspace_allow_dotenv=True
        dotenv_all_text = build_sandbox_instructions(
            SandboxConfig(mode=SandboxMode.COMPUTE_ONLY),
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
            workspace_allow_dotenv=True,
        )
        assert "`.env*` files are synced" in dotenv_all_text
        assert "must not be printed, encoded" in dotenv_all_text
        assert "base64" in dotenv_all_text.lower()

        dotenv_scoped_text = build_sandbox_instructions(
            SandboxConfig(mode=SandboxMode.SCOPED_EGRESS),
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
            workspace_dotenv_allowed_keys=("PUBLIC_KEY", "READONLY_TOKEN"),
        )
        assert "only allowlisted `.env` keys (`PUBLIC_KEY`, `READONLY_TOKEN`) are synced" in (
            dotenv_scoped_text
        )
        assert "must not be printed, encoded" in dotenv_scoped_text

        # Toolkit passes workspace_allow_dotenv & workspace_dotenv_allowed_keys into instructions
        backend = FakeSandboxBackend()
        cfg = SandboxConfig(
            mode=SandboxMode.SCOPED_EGRESS,
            workspace_dotenv_allowed_keys=("SAFE_KEY",),
        )
        tk = OpenShellSandboxToolkit(
            SandboxSessionManager(cfg, backend),
            host_workspace_dir=Path("/tmp/unused"),
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
        )
        assert tk.instructions is not None
        assert "`SAFE_KEY`" in tk.instructions
        assert "### Security & Secret Handling" in tk.instructions

        # Docstrings carry concise security boundaries
        run_doc = OpenShellSandboxToolkit.run_python_in_sandbox.__doc__ or ""
        export_doc = OpenShellSandboxToolkit.export_artifact.__doc__ or ""
        assert "exfiltrate" in run_doc.lower() or "credentials" in run_doc.lower()
        assert "credential" in export_doc.lower()

    async def test_p02_tool_rename_and_deprecated_wrapper(self) -> None:
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(mgr)

        assert "run_python_in_sandbox" in tk.async_functions
        assert "run_python" not in tk.async_functions
        assert "run_python" not in tk.functions
        assert set(tk.async_functions) == {"run_python_in_sandbox", "export_artifact"}

        with pytest.warns(DeprecationWarning, match="run_python_in_sandbox"):
            raw = await tk.run_python("print('compat')", purpose="compat check")
        parsed = json.loads(raw)
        assert parsed["status"] == "success"
        assert parsed["stdout"] == "ok\n"

    async def test_p03_sync_in_credential_alignment_and_dotenv_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        ws = tmp_path / "ws_creds"
        ws.mkdir()
        (ws / "safe.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        (ws / ".env.example").write_text("EXAMPLE=1\n", encoding="utf-8")
        (ws / ".env.sample").write_text("SAMPLE=1\n", encoding="utf-8")

        # Newly aligned credential directories
        for cred_dir in (".ssh", ".aws", ".gnupg", ".kube"):
            d = ws / cred_dir
            d.mkdir()
            (d / "config").write_text("secret", encoding="utf-8")

        # Newly aligned credential files & globs
        for cred_file in (
            "prod.tfvars",
            "terraform.tfstate",
            "terraform.tfstate.backup",
            ".pgpass",
            "id_dsa",
            "id_ecdsa.pub",
            "credentials",
            ".envrc",
            ".env",
            ".netrc",
            ".pypirc",
            "cert.p12",
            "cert.pfx",
        ):
            (ws / cred_file).write_text("secret", encoding="utf-8")

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
        )
        await tk.run_python_in_sandbox("print(1)", purpose="check sync exclusions")
        sb_name = mgr.sandbox_name()
        assert sorted(backend.files[sb_name]) == [
            "/sandbox/workspace/.env.example",
            "/sandbox/workspace/.env.sample",
            "/sandbox/workspace/safe.csv",
        ]

        # Enabling workspace_allow_dotenv=True emits a warning
        with caplog.at_level(logging.WARNING, logger="agno_harness.sandbox.toolkit"):
            OpenShellSandboxToolkit(
                mgr,
                host_workspace_dir=ws,
                workspace_sync=WorkspaceSyncMode.READ_ONLY,
                workspace_allow_dotenv=True,
            )
        assert any("workspace_allow_dotenv=True" in rec.message for rec in caplog.records)

    def test_p04_secret_redactor_patterns_literals_and_encodings(self) -> None:
        import agno_harness

        assert agno_harness.SecretRedactor is SecretRedactor

        explicit_secret = "MyCustomSecret+/=9876"
        redactor = SecretRedactor(secrets=[explicit_secret])

        # 1. PEM private key block
        pem = (
            "prefix\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEAtokenbody12345\n"
            "-----END RSA PRIVATE KEY-----\n"
            "suffix"
        )
        redacted_pem = redactor.redact(pem)
        assert "MIIEpAIBAAKCAQEAtokenbody12345" not in redacted_pem
        assert "prefix" in redacted_pem and "suffix" in redacted_pem

        # 2. Authorization Bearer & Basic headers
        auth_text = (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def\n"
            "Authorization: Basic dXNlcjpzZWNyZXRwYXNz\n"
        )
        redacted_auth = redactor.redact(auth_text)
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted_auth
        assert "dXNlcjpzZWNyZXRwYXNz" not in redacted_auth
        assert "Authorization: Bearer [REDACTED]" in redacted_auth
        assert "Authorization: Basic [REDACTED]" in redacted_auth

        # 3. Built-in provider tokens (sk-, sk-proj-, sk-ant-, GitHub, AWS, Slack)
        tokens = [
            "sk-1234567890abcdef1234",
            "sk-proj-abc1234567890xyz99",
            "sk-ant-api03-abcdef1234567890",
            "ghp_1234567890abcdefghij123456",
            "github_pat_11ABCDEF0123456789_xyz987654321",
            "AKIAIOSFODNN7EXAMPLE",
            "xoxb-123456789012-abcdefghijkl",
        ]
        for tok in tokens:
            out = redactor.redact(f"found {tok} in output")
            assert tok not in out, f"Failed to redact token {tok!r}: {out!r}"
            assert "[REDACTED]" in out

        # 4. High-entropy secret/token/api_key/password assignments (keeping keys readable)
        assign_text = (
            "DB_PASSWORD=S3cr3t!Pass9988\n"
            '{"api_key": "k9Xm2pQ8vL4nR7wZ", "token_count": 12345678}\n'
            'client_secret = "placeholder"\n'
        )
        redacted_assign = redactor.redact(assign_text)
        assert "S3cr3t!Pass9988" not in redacted_assign
        assert "DB_PASSWORD=[REDACTED]" in redacted_assign
        assert "k9Xm2pQ8vL4nR7wZ" not in redacted_assign
        assert '"api_key": "[REDACTED]"' in redacted_assign
        assert '"token_count": 12345678' in redacted_assign
        assert '"placeholder"' in redacted_assign

        # 5. Explicit literal + Base64 (std, urlsafe, unpadded) + URL-encoded (quote, quote_plus)
        b64_std = base64.b64encode(explicit_secret.encode()).decode()
        b64_std_nopad = b64_std.rstrip("=")
        b64_url = base64.urlsafe_b64encode(explicit_secret.encode()).decode()
        b64_url_nopad = b64_url.rstrip("=")
        url_q = quote(explicit_secret, safe="")
        url_qp = quote_plus(explicit_secret)

        for variant in (
            explicit_secret,
            b64_std,
            b64_std_nopad,
            b64_url,
            b64_url_nopad,
            url_q,
            url_qp,
        ):
            res = redactor.redact(f"leaked={variant} done")
            assert variant not in res, f"Variant {variant!r} leaked in {res!r}"
            assert res == "leaked=[REDACTED] done"

    async def test_p04_toolkit_redacts_outputs_hints_exceptions_and_harvests_dotenv(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_redact"
        ws.mkdir()
        harvested_v1 = "HarvSecret_One_98765"
        harvested_v2 = "HarvSecret_Two_54321"
        (ws / ".env").write_text(
            f"SERVICE_TOKEN={harvested_v1}\n"
            "DEBUG=true\n"
            "PORT=80801234\n"
            "NOTE=placeholder\n"
            "SHORT=abc\n",
            encoding="utf-8",
        )

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
            redact_secrets=["ExplicitSecret_42"],
        )

        b64_harv = base64.b64encode(harvested_v1.encode()).decode().rstrip("=")
        backend.next_exec_result = ExecResult(
            exit_code=1,
            stdout=f"raw={harvested_v1} b64={b64_harv} port=80801234 note=placeholder",
            stderr="err ExplicitSecret_42 and AKIAIOSFODNN7EXAMPLE",
            elapsed_seconds=0.5,
            recovery_hint="Retry without sk-proj-1234567890abcdef12",
        )
        res1 = json.loads(await tk.run_python_in_sandbox("print(1)", purpose="redact test"))
        assert harvested_v1 not in res1["stdout"]
        assert b64_harv not in res1["stdout"]
        assert "port=80801234" in res1["stdout"]
        assert "note=placeholder" in res1["stdout"]
        assert "ExplicitSecret_42" not in res1["stderr"]
        assert "AKIAIOSFODNN7EXAMPLE" not in res1["stderr"]
        assert "sk-proj-1234567890abcdef12" not in res1["recovery_hint"]

        # Re-sync after .env changes updates harvested secrets cleanly (old removed, new added)
        (ws / ".env").write_text(f"SERVICE_TOKEN={harvested_v2}\n", encoding="utf-8")
        backend.next_exec_result = ExecResult(
            exit_code=0,
            stdout=f"new={harvested_v2}",
            stderr="",
            elapsed_seconds=0.1,
        )
        res2 = json.loads(await tk.run_python_in_sandbox("print(2)", purpose="resync redact"))
        sb_name = mgr.sandbox_name()
        assert harvested_v2 not in res2["stdout"]
        assert harvested_v2 in tk.redactor_for(sb_name).known_secrets
        assert harvested_v1 not in tk.redactor_for(sb_name).known_secrets
        # Base explicit-only redactor never merges per-sandbox harvested secrets
        assert harvested_v2 not in tk.redactor.known_secrets

        # Caught exception is redacted BEFORE returning JSON and emitting EVENT_SANDBOX_EXEC_FINISHED
        channel = SideChannel()
        with (
            bind_channel(channel),
            patch.object(
                backend,
                "exec_python",
                side_effect=RuntimeError("boom with ExplicitSecret_42 and AKIAIOSFODNN7EXAMPLE"),
            ),
        ):
            err_res = json.loads(await tk.run_python_in_sandbox("print(3)", purpose="exc redact"))

        assert err_res["status"] == "error"
        assert "ExplicitSecret_42" not in err_res["error"]
        assert "AKIAIOSFODNN7EXAMPLE" not in err_res["error"]
        events = channel.drain_nowait()
        finished = [e for e in events if e.event_name == EVENT_SANDBOX_EXEC_FINISHED]
        assert len(finished) == 1
        assert "ExplicitSecret_42" not in finished[0].payload["error"]
        assert "AKIAIOSFODNN7EXAMPLE" not in finished[0].payload["error"]

        # redact_output=False opts out cleanly
        tk_off = OpenShellSandboxToolkit(mgr, redact_output=False)
        backend.next_exec_result = ExecResult(
            exit_code=0, stdout="AKIAIOSFODNN7EXAMPLE", stderr="", elapsed_seconds=0.1
        )
        raw_res = json.loads(await tk_off.run_python_in_sandbox("print(4)", purpose="no redact"))
        assert raw_res["stdout"] == "AKIAIOSFODNN7EXAMPLE"

    async def test_p11_scoped_dotenv_key_allowlist(self, tmp_path: Path) -> None:
        # Config normalization and validation
        cfg = SandboxConfig(
            mode=SandboxMode.SCOPED_EGRESS,
            workspace_dotenv_allowed_keys=[" ALLOWED_A ", "ALLOWED_B", "ALLOWED_A"],
        )
        assert cfg.workspace_dotenv_allowed_keys == ("ALLOWED_A", "ALLOWED_B")

        with pytest.raises(ValidationError):
            SandboxConfig(workspace_dotenv_allowed_keys="BARE_STRING")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            SandboxConfig(workspace_dotenv_allowed_keys=["BAD=KEY"])

        ws = tmp_path / "ws_scoped_env"
        ws.mkdir()
        (ws / ".env").write_text(
            "# comment\n"
            "ALLOWED_A=public-endpoint-1\n"
            "export ALLOWED_B='SecretAllowlisted_99'\n"
            "FORBIDDEN_KEY=SuperPrivateMasterKey_777\n",
            encoding="utf-8",
        )
        (ws / ".env.example").write_text("FORBIDDEN_KEY=example_only\n", encoding="utf-8")

        backend = FakeSandboxBackend()
        uploaded_local_paths: list[Path] = []
        orig_upload = backend.upload_file

        async def _spy_upload(
            name: str,
            local_path: Path,
            sandbox_path: str,
            *,
            workspace: str,
            allowed_root: str = "/sandbox/data",
        ) -> str:
            uploaded_local_paths.append(local_path)
            return await orig_upload(
                name, local_path, sandbox_path, workspace=workspace, allowed_root=allowed_root
            )

        backend.upload_file = _spy_upload  # type: ignore[method-assign]

        mgr = SandboxSessionManager(cfg, backend)
        # Toolkit inherits config allowlist when toolkit arg is omitted
        tk_inherited = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
        )
        assert tk_inherited.workspace_dotenv_allowed_keys == ("ALLOWED_A", "ALLOWED_B")

        # Toolkit arg overrides config allowlist
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
            workspace_dotenv_allowed_keys=["ALLOWED_B"],
        )
        assert tk.workspace_dotenv_allowed_keys == ("ALLOWED_B",)

        await tk.run_python_in_sandbox("print(1)", purpose="scoped dotenv 1")
        sb_name = mgr.sandbox_name()
        uploaded_env = backend.files[sb_name]["/sandbox/workspace/.env"].decode("utf-8")
        assert "ALLOWED_B=SecretAllowlisted_99" in uploaded_env
        assert "ALLOWED_A" not in uploaded_env
        assert "FORBIDDEN_KEY" not in uploaded_env
        assert "SuperPrivateMasterKey_777" not in uploaded_env

        # .env.example stays unfiltered
        assert (
            b"FORBIDDEN_KEY=example_only"
            in backend.files[sb_name]["/sandbox/workspace/.env.example"]
        )

        # Temp file used for filtered upload must be cleaned up
        temp_uploads = [p for p in uploaded_local_paths if ".ah_dotenv_" in p.name]
        assert len(temp_uploads) == 1
        assert not temp_uploads[0].exists()

        # Modifying ONLY a non-allowlisted key does NOT trigger a re-upload
        uploads_before = sum(1 for c in backend.calls if c[0] == "upload_file")
        (ws / ".env").write_text(
            "ALLOWED_A=changed-still-excluded\n"
            "ALLOWED_B=SecretAllowlisted_99\n"
            "FORBIDDEN_KEY=DifferentMasterKey_888\n",
            encoding="utf-8",
        )
        await tk.run_python_in_sandbox("print(2)", purpose="non-allowlisted edit")
        assert sum(1 for c in backend.calls if c[0] == "upload_file") == uploads_before

        # Modifying an allowlisted key DOES trigger incremental re-upload and redactor update
        (ws / ".env").write_text(
            "ALLOWED_B=UpdatedAllowlisted_42\nFORBIDDEN_KEY=DifferentMasterKey_888\n",
            encoding="utf-8",
        )
        await tk.run_python_in_sandbox("print(3)", purpose="allowlisted edit")
        assert sum(1 for c in backend.calls if c[0] == "upload_file") == uploads_before + 1
        updated_env = backend.files[sb_name]["/sandbox/workspace/.env"].decode("utf-8")
        assert "ALLOWED_B=UpdatedAllowlisted_42" in updated_env
        assert "FORBIDDEN_KEY" not in updated_env
        assert "UpdatedAllowlisted_42" in tk.redactor_for(sb_name).known_secrets
        assert "SecretAllowlisted_99" not in tk.redactor_for(sb_name).known_secrets
        assert "DifferentMasterKey_888" not in tk.redactor_for(sb_name).known_secrets
        assert "UpdatedAllowlisted_42" not in tk.redactor.known_secrets

    async def test_p12_export_and_sync_out_secret_guard(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        ws = tmp_path / "ws_out_guard"
        ws.mkdir()
        artifacts = tmp_path / "artifacts"

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            artifact_root_dir=artifacts,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
            redact_secrets=["ExportSecret_9999"],
        )

        sb_name = await mgr.ensure_ready()
        # Populate outputs with credential paths, leaky text, binary, and non-UTF-8 files
        backend.files[sb_name]["/sandbox/outputs/.env"] = b"API_KEY=ExportSecret_9999\n"
        backend.files[sb_name]["/sandbox/outputs/.ssh/id_rsa"] = b"PRIVATE"
        backend.files[sb_name]["/sandbox/outputs/.aws/credentials"] = b"AWS"
        backend.files[sb_name]["/sandbox/outputs/sub/server.key"] = b"KEY"
        backend.files[sb_name]["/sandbox/outputs/prod.tfstate"] = b"{}"
        backend.files[sb_name]["/sandbox/outputs/sub/.pgpass"] = b"pg"
        backend.files[sb_name]["/sandbox/outputs/.envrc"] = b"export X=1"
        backend.files[sb_name]["/sandbox/outputs/report.json"] = (
            b'{"msg": "leaked ExportSecret_9999 and AKIAIOSFODNN7EXAMPLE"}\n'
        )
        backend.files[sb_name]["/sandbox/outputs/chart.png"] = (
            b"\x89PNG\r\n\x1a\nExportSecret_9999\x00binary"
        )
        backend.files[sb_name]["/sandbox/outputs/latin1.txt"] = b"\xff\xfeExportSecret_9999"

        # 1. export_artifact blocks credential source paths and credential destination filenames
        for blocked_src in (
            "/sandbox/outputs/.env",
            "/sandbox/outputs/.ssh/id_rsa",
            "/sandbox/outputs/.aws/credentials",
            "/sandbox/outputs/sub/server.key",
            "/sandbox/outputs/prod.tfstate",
            "/sandbox/outputs/sub/.pgpass",
            "/sandbox/outputs/.envrc",
        ):
            res = json.loads(await tk.export_artifact(blocked_src, filename="innocent.txt"))
            assert res["status"] == "error", f"Expected block for {blocked_src}"
            assert not (artifacts / "innocent.txt").exists()

        res_bad_dest = json.loads(
            await tk.export_artifact("/sandbox/outputs/report.json", filename=".env")
        )
        assert res_bad_dest["status"] == "error"
        assert not (artifacts / ".env").exists()

        # 2. export_artifact redacts small UTF-8 text deliverables, leaves binary & non-UTF-8 untouched
        ok_json = json.loads(await tk.export_artifact("/sandbox/outputs/report.json"))
        assert ok_json["status"] == "success"
        persisted_json = (artifacts / "report.json").read_text(encoding="utf-8")
        assert "ExportSecret_9999" not in persisted_json
        assert "AKIAIOSFODNN7EXAMPLE" not in persisted_json
        assert "[REDACTED]" in persisted_json
        assert ok_json["size_bytes"] == (artifacts / "report.json").stat().st_size

        ok_png = json.loads(await tk.export_artifact("/sandbox/outputs/chart.png"))
        assert ok_png["status"] == "success"
        assert (artifacts / "chart.png").read_bytes() == (
            b"\x89PNG\r\n\x1a\nExportSecret_9999\x00binary"
        )

        ok_latin = json.loads(await tk.export_artifact("/sandbox/outputs/latin1.txt"))
        assert ok_latin["status"] == "success"
        assert (artifacts / "latin1.txt").read_bytes() == b"\xff\xfeExportSecret_9999"

        # 3. _sync_workspace_out skips credential paths with warning & redacts text deliverables
        with caplog.at_level(logging.WARNING, logger="agno_harness.sandbox.toolkit"):
            await tk.run_python_in_sandbox("print('sync out')", purpose="sync-out guard")

        out_dir = ws / "outputs"
        assert not (out_dir / ".env").exists()
        assert not (out_dir / ".ssh" / "id_rsa").exists()
        assert not (out_dir / ".aws" / "credentials").exists()
        assert not (out_dir / "sub" / "server.key").exists()
        assert not (out_dir / "prod.tfstate").exists()
        assert not (out_dir / "sub" / ".pgpass").exists()
        assert not (out_dir / ".envrc").exists()
        assert any("Skipping sync-OUT for blocked credential" in r.message for r in caplog.records)

        synced_report = (out_dir / "report.json").read_text(encoding="utf-8")
        assert "ExportSecret_9999" not in synced_report
        assert "AKIAIOSFODNN7EXAMPLE" not in synced_report
        assert "[REDACTED]" in synced_report
        assert (out_dir / "chart.png").read_bytes() == (
            b"\x89PNG\r\n\x1a\nExportSecret_9999\x00binary"
        )
        assert (out_dir / "latin1.txt").read_bytes() == b"\xff\xfeExportSecret_9999"

    def test_review_p01_p13_p22_p24_redos_suffixed_keys_parens_placeholder_and_lower_pct(
        self,
    ) -> None:
        redactor = SecretRedactor(secrets=["MySecret+/=9876"])

        # P0-1: linear-time behavior on adversarial inputs (well under 0.5s each)
        t0 = time.monotonic()
        assert redactor.redact("a" * 200_000) == "a" * 200_000
        assert time.monotonic() - t0 < 0.5

        t1 = time.monotonic()
        pem_spam = "-----BEGIN PRIVATE KEY-----\n" * 5_000
        assert redactor.redact(pem_spam) == "[REDACTED]"
        assert time.monotonic() - t1 < 0.5

        # P1-3: suffixed keys redacted, non-secret suffixes & function calls preserved,
        # passwords with parentheses still redacted
        sample = (
            "API_KEY_PROD=ProdKey987654321\n"
            "OPENAI_API_KEY_2=KeyTwo9876543210\n"
            "DB_PASSWORD_PRIMARY=DbPass!Primary99\n"
            "ACCESS_TOKEN_V2=TokV2_9876543210\n"
            "API_KEY=S3cr3t(Pass)9988\n"
            "api_key_name=my_key_identifier\n"
            "token_count=99887766\n"
            "secret_path=/sandbox/data/items.csv\n"
            "token=get_token('prod_name')\n"
        )
        out = redactor.redact(sample)
        for leaked in (
            "ProdKey987654321",
            "KeyTwo9876543210",
            "DbPass!Primary99",
            "TokV2_9876543210",
            "S3cr3t(Pass)9988",
        ):
            assert leaked not in out, f"{leaked!r} leaked in {out!r}"
        assert "API_KEY_PROD=[REDACTED]" in out
        assert "OPENAI_API_KEY_2=[REDACTED]" in out
        assert "DB_PASSWORD_PRIMARY=[REDACTED]" in out
        assert "ACCESS_TOKEN_V2=[REDACTED]" in out
        assert "API_KEY=[REDACTED]" in out
        assert "api_key_name=my_key_identifier" in out
        assert "token_count=99887766" in out
        assert "secret_path=/sandbox/data/items.csv" in out
        assert "token=get_token('prod_name')" in out

        # P2-2: custom placeholder with regex backreference syntax must not raise re.error
        bs_redactor = SecretRedactor(
            secrets=["ExplicitBackslashSecret"],
            placeholder=r"\1[REDACTED]",
        )
        bs_text = (
            "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.a.b\n"
            "AKIAIOSFODNN7EXAMPLE\n"
            "DB_PASSWORD=S3cr3t!Pass9988\n"
            "ExplicitBackslashSecret\n"
        )
        bs_out = bs_redactor.redact(bs_text)
        assert "AKIAIOSFODNN7EXAMPLE" not in bs_out
        assert "S3cr3t!Pass9988" not in bs_out
        assert r"\1[REDACTED]" in bs_out

        # P2-4: lowercase %xx URL-encoded variant is also redacted
        lower_pct = (
            quote("MySecret+/=9876", safe="")
            .replace("%2B", "%2b")
            .replace("%2F", "%2f")
            .replace("%3D", "%3d")
        )
        assert "%2f" in lower_pct
        assert redactor.redact(f"q={lower_pct}") == "q=[REDACTED]"

    async def test_review_p02_p11_broad_text_deliverables_and_atomic_download(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_broad"
        ws.mkdir()
        artifacts = tmp_path / "artifacts"

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            artifact_root_dir=artifacts,
            host_workspace_dir=ws,
            workspace_sync=WorkspaceSyncMode.READ_WRITE,
            redact_secrets=["DeliverableSecret_77"],
        )

        sb_name = await mgr.ensure_ready()
        backend.files[sb_name]["/sandbox/outputs/events.jsonl"] = b'{"k": "DeliverableSecret_77"}\n'
        backend.files[sb_name]["/sandbox/outputs/script.py"] = b'SECRET = "DeliverableSecret_77"\n'
        backend.files[sb_name]["/sandbox/outputs/summary"] = (
            b"plain extensionless DeliverableSecret_77\n"
        )
        backend.files[sb_name]["/sandbox/outputs/data.parquet"] = b"PAR1DeliverableSecret_77"

        # Verify temp file permissions (0o600) during atomic download
        seen_modes: list[int] = []
        orig_redact = tk._redact_file_if_text

        def _spy_redact(local_path: Path, **kwargs: Any) -> bool:
            seen_modes.append(stat.S_IMODE(local_path.stat().st_mode))
            return orig_redact(local_path, **kwargs)

        with patch.object(tk, "_redact_file_if_text", side_effect=_spy_redact):
            for fname in ("events.jsonl", "script.py", "summary", "data.parquet"):
                res = json.loads(await tk.export_artifact(f"/sandbox/outputs/{fname}"))
                assert res["status"] == "success"

        assert seen_modes and all(m == 0o600 for m in seen_modes)
        assert "DeliverableSecret_77" not in (artifacts / "events.jsonl").read_text("utf-8")
        assert "DeliverableSecret_77" not in (artifacts / "script.py").read_text("utf-8")
        assert "DeliverableSecret_77" not in (artifacts / "summary").read_text("utf-8")
        # Binary container fast-skipped untouched
        assert (artifacts / "data.parquet").read_bytes() == b"PAR1DeliverableSecret_77"

        # Same broad scanning in _sync_workspace_out
        await tk.run_python_in_sandbox("print(1)", purpose="broad sync-out")
        out_dir = ws / "outputs"
        assert "DeliverableSecret_77" not in (out_dir / "events.jsonl").read_text("utf-8")
        assert "DeliverableSecret_77" not in (out_dir / "script.py").read_text("utf-8")
        assert "DeliverableSecret_77" not in (out_dir / "summary").read_text("utf-8")
        assert (out_dir / "data.parquet").read_bytes() == b"PAR1DeliverableSecret_77"

        # P1-1: If redaction raises, local_target is NOT created with raw secrets and no temp files remain
        atomic_artifacts = tmp_path / "atomic_fail"
        tk_fail = OpenShellSandboxToolkit(
            mgr,
            artifact_root_dir=atomic_artifacts,
            redact_secrets=["DeliverableSecret_77"],
        )
        with (
            patch.object(tk_fail, "_redact_file_if_text", side_effect=RuntimeError("redact boom")),
            pytest.raises(RuntimeError, match="redact boom"),
        ):
            await tk_fail.export_artifact("/sandbox/outputs/summary")
        assert not (atomic_artifacts / "summary").exists()
        assert list(atomic_artifacts.glob(".ah_dl_*")) == []

    async def test_review_p12_symlink_protection_in_export_and_backend(
        self, tmp_path: Path
    ) -> None:
        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        artifacts = tmp_path / "sym_artifacts"
        tk = OpenShellSandboxToolkit(mgr, artifact_root_dir=artifacts)

        sb_name = await mgr.ensure_ready()
        # Simulate a symlink inside /sandbox/outputs (not returned as a regular file by list_files)
        backend.symlinks.setdefault(sb_name, {})["/sandbox/outputs/summary.out"] = (
            "/sandbox/workspace/.env"
        )
        res = json.loads(await tk.export_artifact("/sandbox/outputs/summary.out"))
        assert res["status"] == "error"
        assert "symlink" in res["error"].lower() or "regular file" in res["error"].lower()
        assert not (artifacts / "summary.out").exists()
        assert not any(c[0] == "download_file" for c in backend.calls)

        # Direct OpenShellBackend.download_file refuses symlinks (exit 3) and root escapes (exit 4)
        real_backend = OpenShellBackend()
        cli_mock = AsyncMock(return_value=(0, "", ""))
        with (
            patch.object(
                real_backend,
                "exec_python",
                AsyncMock(
                    return_value=ExecResult(
                        exit_code=3, stdout="", stderr="not_regular_file", elapsed_seconds=0.01
                    )
                ),
            ),
            patch("agno_harness.sandbox.openshell_backend._run_cli", cli_mock),
            pytest.raises(ValueError, match="symlink"),
        ):
            await real_backend.download_file(
                "sb-0123456789ab",
                "/sandbox/outputs/summary.out",
                tmp_path / "out.txt",
                workspace="default",
            )
        assert cli_mock.await_count == 0

        with (
            patch.object(
                real_backend,
                "exec_python",
                AsyncMock(
                    return_value=ExecResult(
                        exit_code=4,
                        stdout="",
                        stderr="escapes_allowed_root",
                        elapsed_seconds=0.01,
                    )
                ),
            ),
            patch("agno_harness.sandbox.openshell_backend._run_cli", cli_mock),
            pytest.raises(ValueError, match="escapes"),
        ):
            await real_backend.download_file(
                "sb-0123456789ab",
                "/sandbox/outputs/linkdir/file.txt",
                tmp_path / "out2.txt",
                workspace="default",
            )
        assert cli_mock.await_count == 0

    async def test_review_p14_p16_per_sandbox_redactors_and_retain_after_host_delete(
        self, tmp_path: Path
    ) -> None:
        ws_root = tmp_path / "multi_ws"
        ws_alice = ws_root / "alice" / "tA"
        ws_bob = ws_root / "bob" / "tB"
        ws_alice.mkdir(parents=True)
        ws_bob.mkdir(parents=True)
        (ws_alice / ".env").write_text("USER_SECRET=AliceOnlySecret_9999\n", encoding="utf-8")
        (ws_bob / ".env").write_text("USER_SECRET=BobOnlySecret_8888\n", encoding="utf-8")

        backend = FakeSandboxBackend()
        mgr = SandboxSessionManager(SandboxConfig(), backend)
        tk = OpenShellSandboxToolkit(
            mgr,
            host_workspace_dir=str(ws_root / "{user_id}" / "{thread_id}"),
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
        )

        scope_alice = make_run_scope(thread_id="tA", run_id="rA", user_id="alice")
        scope_bob = make_run_scope(thread_id="tB", run_id="rB", user_id="bob")

        # Sync both users' workspaces
        with bind_scope(scope_alice):
            backend.next_exec_result = ExecResult(
                exit_code=0,
                stdout="a=AliceOnlySecret_9999 b=BobOnlySecret_8888",
                stderr="",
                elapsed_seconds=0.1,
            )
            res_a = json.loads(await tk.run_python_in_sandbox("print(1)", purpose="alice turn 1"))

        with bind_scope(scope_bob):
            backend.next_exec_result = ExecResult(
                exit_code=0,
                stdout="a=AliceOnlySecret_9999 b=BobOnlySecret_8888",
                stderr="",
                elapsed_seconds=0.1,
            )
            res_b = json.loads(await tk.run_python_in_sandbox("print(1)", purpose="bob turn 1"))

        # P1-4: Strict per-sandbox isolation (no cross-session secret merging)
        assert "AliceOnlySecret_9999" not in res_a["stdout"]
        assert "BobOnlySecret_8888" in res_a["stdout"]
        assert "BobOnlySecret_8888" not in res_b["stdout"]
        assert "AliceOnlySecret_9999" in res_b["stdout"]
        assert tk.redactor.known_secrets == frozenset()

        # P1-6: Deleting host .env before Turn 2 STILL redacts Alice's previously synced secret
        (ws_alice / ".env").unlink()
        with bind_scope(scope_alice):
            backend.next_exec_result = ExecResult(
                exit_code=0,
                stdout="still_in_sandbox=AliceOnlySecret_9999",
                stderr="",
                elapsed_seconds=0.1,
            )
            res_a2 = json.loads(
                await tk.run_python_in_sandbox("print(2)", purpose="alice after host delete")
            )
        assert "AliceOnlySecret_9999" not in res_a2["stdout"]

        # Once Alice's sandbox is cleaned up / recreated (generation bump), stale secret is cleared
        sb_alice = mgr.sandbox_name(user_id="alice", thread_id="tA")
        await mgr.cleanup(sb_alice)
        with bind_scope(scope_alice):
            backend.next_exec_result = ExecResult(
                exit_code=0,
                stdout="fresh_sandbox=AliceOnlySecret_9999",
                stderr="",
                elapsed_seconds=0.1,
            )
            res_a3 = json.loads(
                await tk.run_python_in_sandbox("print(3)", purpose="alice after recreate")
            )
        assert "AliceOnlySecret_9999" in res_a3["stdout"]

    def test_review_p15_p21_p25_dotenv_edge_cases_config_validation_and_dedup_prompt(
        self,
    ) -> None:
        import io

        from dotenv import dotenv_values

        from agno_harness.sandbox.redaction import filter_dotenv_content, parse_dotenv_entries

        # P1-5: UTF-8 BOM on first line, multiline quoted values, and $ escaping
        bom_dotenv = (
            "\ufeffFIRST_BOM_KEY=BomSecret_12345\n"
            'NON_ALLOWED="line1\n'
            "ALLOWED_KEY=injected_must_not_leak\n"
            'line3"\n'
            "SINGLE_MULTI='alpha\n"
            "ALLOWED_KEY=single_injected\n"
            "omega'\n"
            'ALLOWED_MULTI="multi_line_1\nmulti_line_2"\n'
            "DOLLAR_SIMPLE=p$ssword_123\n"
            "DOLLAR_QUOTE=p$ss'word_456\n"
        )
        entries = dict(parse_dotenv_entries(bom_dotenv))
        assert entries["FIRST_BOM_KEY"] == "BomSecret_12345"
        assert "ALLOWED_KEY" not in entries
        assert entries["ALLOWED_MULTI"] == "multi_line_1\nmulti_line_2"
        assert entries["DOLLAR_SIMPLE"] == "p$ssword_123"
        assert entries["DOLLAR_QUOTE"] == "p$ss'word_456"

        rendered, kept = filter_dotenv_content(
            bom_dotenv,
            ["FIRST_BOM_KEY", "ALLOWED_KEY", "ALLOWED_MULTI", "DOLLAR_SIMPLE", "DOLLAR_QUOTE"],
        )
        assert "injected_must_not_leak" not in rendered
        assert "single_injected" not in rendered
        assert "DOLLAR_SIMPLE='p$ssword_123'" in rendered
        assert r'DOLLAR_QUOTE="p\$ss' in rendered
        assert [k for k, _ in kept] == [
            "FIRST_BOM_KEY",
            "ALLOWED_MULTI",
            "DOLLAR_SIMPLE",
            "DOLLAR_QUOTE",
        ]
        # Round-trip cleanly through both our parser and python-dotenv without $ interpolation
        reparsed = dict(parse_dotenv_entries(rendered))
        assert reparsed == dict(kept)
        py_dotenv = dotenv_values(stream=io.StringIO(rendered))
        assert py_dotenv["FIRST_BOM_KEY"] == "BomSecret_12345"
        assert py_dotenv["DOLLAR_SIMPLE"] == "p$ssword_123"
        assert py_dotenv["ALLOWED_MULTI"] == "multi_line_1\nmulti_line_2"

        # P2-1: normalize_dotenv_allowed_keys rejects mappings, scalars, and invalid identifiers
        for bad_allowlist in (
            {"FOO": "bar"},
            12345,
            ["123_INVALID"],
            ["FOO-BAR"],
            ["FOO.BAR"],
            [""],
        ):
            with pytest.raises(ValidationError):
                SandboxConfig(workspace_dotenv_allowed_keys=bad_allowlist)  # type: ignore[arg-type]

        # P2-5: deduplicated Security & Secret Handling bullets when COMPUTE_ONLY + dotenv=True
        dedup_prompt = build_sandbox_instructions(
            SandboxConfig(mode=SandboxMode.COMPUTE_ONLY),
            workspace_sync=WorkspaceSyncMode.READ_ONLY,
            workspace_allow_dotenv=True,
        )
        assert dedup_prompt.count("/proc/*/environ") == 1
