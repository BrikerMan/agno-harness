"""OpenShell backend implementation for ``agno_harness.sandbox``."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import posixpath
import tempfile
import threading
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config import EndpointAccess, EndpointEnforcement, SandboxConfig, SandboxMode
from .naming import validate_sandbox_subpath
from .protocol import (
    ExecResult,
    HeartbeatCallback,
    PreflightReport,
    SandboxFileInfo,
    SandboxState,
)

# OpenShell gRPC ExecSandbox rejects single command arguments > 32,768 bytes.
# Scripts exceeding this threshold are transparently uploaded to /tmp and run via runpy.
MAX_INLINE_CODE_BYTES = 24_576

_PHASE_READY = 2
_PHASE_STOPPED = 7
_PHASE_SUSPENDED = 12

_LIST_FILES_SCRIPT_TEMPLATE = """\
import datetime
import json
import os
import stat

root = {root_literal}
entries = []
if os.path.isdir(root):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            mtime = datetime.datetime.fromtimestamp(
                st.st_mtime, tz=datetime.timezone.utc
            ).isoformat()
            entries.append({{"path": full, "size_bytes": int(st.st_size), "modified_at": mtime}})
entries.sort(key=lambda item: item["path"])
print(json.dumps(entries))
"""


_VERIFY_REGULAR_FILE_SCRIPT_TEMPLATE = """\
import os
import stat
import sys

target = {target_literal}
root = {root_literal}
try:
    st = os.lstat(target)
except OSError as exc:
    sys.stderr.write(f"missing_or_unreadable: {{exc}}\\n")
    raise SystemExit(2)
if not stat.S_ISREG(st.st_mode):
    sys.stderr.write("not_regular_file\\n")
    raise SystemExit(3)
real_root = os.path.realpath(root)
real_target = os.path.realpath(target)
if os.path.commonpath([real_root, real_target]) != real_root or real_target == real_root:
    sys.stderr.write("escapes_allowed_root\\n")
    raise SystemExit(4)
"""


def _import_openshell() -> Any:
    try:
        import openshell
    except ImportError as exc:
        raise ImportError(
            "The optional 'openshell' package is required for OpenShellBackend. "
            'Install it with: uv add "agno-harness[sandbox]"'
        ) from exc
    return openshell


def render_policy_yaml(config: SandboxConfig) -> str:
    """Render an OpenShell v1 sandbox policy YAML document from ``config``."""
    lines: list[str] = [
        "version: 1",
        "filesystem_policy:",
        "  include_workdir: true",
        "  read_only:",
    ]
    if config.read_only_paths:
        for path in config.read_only_paths:
            lines.append(f"    - {json.dumps(path)}")
    else:
        lines[-1] = "  read_only: []"

    lines.append("  read_write:")
    if config.read_write_paths:
        for path in config.read_write_paths:
            lines.append(f"    - {json.dumps(path)}")
    else:
        lines[-1] = "  read_write: []"

    lines.extend(
        [
            "landlock:",
            "  compatibility: best_effort",
            "process:",
            "  run_as_user: sandbox",
            "  run_as_group: sandbox",
        ]
    )

    if config.mode == SandboxMode.SCOPED_EGRESS and config.allowed_endpoints:
        lines.extend(
            [
                "network_policies:",
                "  scoped_egress:",
                "    name: scoped_egress",
                "    endpoints:",
            ]
        )
        for rule in config.allowed_endpoints:
            lines.extend(
                [
                    f"      - host: {json.dumps(rule.host)}",
                    f"        port: {rule.port}",
                    f"        protocol: {json.dumps(rule.protocol)}",
                    f"        enforcement: {json.dumps(str(rule.enforcement))}",
                    f"        access: {json.dumps(str(rule.access))}",
                ]
            )
        if config.binaries:
            lines.append("    binaries:")
            for binary in config.binaries:
                lines.append(f"      - path: {json.dumps(binary)}")
    else:
        lines.append("network_policies: {}")

    return "\n".join(lines) + "\n"


def detect_recovery_hint(
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool = False,
) -> str | None:
    """Return an actionable recovery hint for timeouts, rate limits, or auth errors."""
    if timed_out or exit_code == 124:
        return (
            "Execution timed out. Narrow the date range or sample window, apply server-side "
            "event/row filtering, persist intermediate results to Parquet/DuckDB under "
            "/sandbox/data, or split the analysis into smaller steps."
        )

    combined = f"{stdout}\n{stderr}".lower()
    if exit_code != 0 or "429" in combined or "401" in combined or "403" in combined:
        if (
            "429" in combined
            or "too many requests" in combined
            or "rate limit" in combined
            or "rate_limit" in combined
        ):
            return (
                "Upstream API rate limit detected (HTTP 429). Narrow the date range, add "
                "server-side filters to reduce page count, or retry with exponential backoff "
                "via tenacity."
            )
        if (
            "401" in combined
            or "403" in combined
            or "unauthorized" in combined
            or "forbidden" in combined
        ):
            return (
                "Authentication or authorization failed (HTTP 401/403). Verify the attached "
                "credential provider name and scopes, and check whether your account uses a "
                "US or EU regional API endpoint."
            )
    return None


def _truncate_streams(
    stdout_chunks: list[bytes],
    stderr_chunks: list[bytes],
    max_output_bytes: int,
) -> tuple[str, str, bool]:
    raw_out = b"".join(stdout_chunks)
    raw_err = b"".join(stderr_chunks)
    total = len(raw_out) + len(raw_err)
    if total <= max_output_bytes:
        return (
            raw_out.decode("utf-8", errors="replace"),
            raw_err.decode("utf-8", errors="replace"),
            False,
        )

    # Preserve stderr budget (up to half) so error tracebacks remain visible alongside stdout.
    err_budget = min(len(raw_err), max(max_output_bytes // 2, max_output_bytes - len(raw_out)))
    out_budget = max(0, max_output_bytes - err_budget)
    notice = f"\n...[truncated to {max_output_bytes} bytes]"

    out_text = raw_out[:out_budget].decode("utf-8", errors="replace")
    if len(raw_out) > out_budget:
        out_text += notice

    err_text = raw_err[:err_budget].decode("utf-8", errors="replace")
    if len(raw_err) > err_budget:
        err_text += notice

    return out_text, err_text, True


def _is_not_found_error(exc: BaseException) -> bool:
    code_attr = getattr(exc, "code", None)
    code_val = code_attr() if callable(code_attr) else code_attr
    if code_val is not None and "NOT_FOUND" in str(code_val):
        return True
    status_code = getattr(exc, "status_code", None)
    if status_code is not None and "NOT_FOUND" in str(status_code):
        return True
    grpc_code = getattr(exc, "grpc_code", None)
    if grpc_code is not None and "NOT_FOUND" in str(grpc_code):
        return True
    return "NOT_FOUND" in str(exc) or "not found" in str(exc).lower()


async def _run_cli(
    args: list[str],
    *,
    timeout_seconds: float | None = 120.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise TimeoutError(
            f"Command timed out after {timeout_seconds}s: {' '.join(args)}"
        ) from None

    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


class OpenShellBackend:
    """``SandboxBackend`` backed by the OpenShell Python SDK and CLI."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        cluster: str | None = None,
        cli_bin: str = "openshell",
        docker_bin: str = "docker",
        ready_timeout_seconds: float = 300.0,
        delete_timeout_seconds: float = 60.0,
    ) -> None:
        self._client = client
        self.cluster = cluster
        self.cli_bin = cli_bin
        self.docker_bin = docker_bin
        self.ready_timeout_seconds = ready_timeout_seconds
        self.delete_timeout_seconds = delete_timeout_seconds

    def _get_client(self) -> Any:
        if self._client is None:
            openshell = _import_openshell()
            self._client = openshell.SandboxClient.from_active_cluster(cluster=self.cluster)
        return self._client

    def build_create_cli_args(
        self,
        name: str,
        config: SandboxConfig,
        policy_path: Path,
    ) -> list[str]:
        """Build the ``openshell sandbox create`` CLI command with resource limits."""
        args = [
            self.cli_bin,
            "sandbox",
            "create",
            "--name",
            name,
            "--workspace",
            config.workspace,
            "--from",
            config.image,
        ]
        if config.cpu is not None:
            args.extend(["--cpu", config.cpu])
        if config.memory is not None:
            args.extend(["--memory", config.memory])
        for provider in config.providers:
            args.extend(["--provider", provider])
        args.extend(["--policy", str(policy_path)])
        return args

    def build_policy_update_cli_args(
        self,
        name: str,
        host: str,
        *,
        port: int = 443,
        workspace: str,
        binaries: Sequence[str] | None = None,
    ) -> list[str]:
        """Build the ``openshell policy update`` CLI command for read-only egress."""
        args = [
            self.cli_bin,
            "policy",
            "update",
            name,
            "--workspace",
            workspace,
            "--add-endpoint",
            f"{host}:{port}:read-only:rest:enforce",
        ]
        for binary in binaries or ():
            args.extend(["--binary", binary])
        args.append("--wait")
        return args

    def _build_sdk_spec(self, config: SandboxConfig) -> Any:
        openshell = _import_openshell()
        openshell_pb2 = openshell.sandbox.openshell_pb2
        datamodel_pb2 = openshell.sandbox.datamodel_pb2

        template = datamodel_pb2.SandboxTemplate(image=config.image)
        spec = openshell_pb2.SandboxSpec(
            template=template,
            providers=list(config.providers),
        )
        spec.policy.version = 1
        spec.policy.filesystem.include_workdir = True
        spec.policy.filesystem.read_only.extend(config.read_only_paths)
        spec.policy.filesystem.read_write.extend(config.read_write_paths)
        spec.policy.landlock.compatibility = "best_effort"
        spec.policy.process.run_as_user = "sandbox"
        spec.policy.process.run_as_group = "sandbox"
        if config.mode == SandboxMode.SCOPED_EGRESS and config.allowed_endpoints:
            rule_entry = spec.policy.network_policies["scoped_egress"]
            rule_entry.name = "scoped_egress"
            for ep in config.allowed_endpoints:
                ep_msg = rule_entry.endpoints.add()
                ep_msg.host = ep.host
                ep_msg.port = ep.port
                ep_msg.protocol = ep.protocol
                ep_msg.enforcement = 1 if ep.enforcement == EndpointEnforcement.ENFORCE else 2
                ep_msg.access = 1 if ep.access == EndpointAccess.READ_ONLY else 3
            for binary in config.binaries:
                b_msg = rule_entry.binaries.add()
                b_msg.path = binary
        return spec

    async def preflight_check(self, config: SandboxConfig) -> PreflightReport:
        """Verify CLI version, SDK version, gateway health, and local image availability."""
        report = PreflightReport(ok=False)

        # 1. OpenShell CLI version
        try:
            rc, out, err = await _run_cli([self.cli_bin, "--version"], timeout_seconds=15.0)
            if rc == 0:
                report.cli_version = out or err or "unknown"
            else:
                report.errors.append(f"OpenShell CLI returned exit code {rc}: {err or out}")
        except FileNotFoundError:
            report.errors.append(f"OpenShell CLI binary {self.cli_bin!r} not found in PATH.")
        except Exception as exc:
            report.errors.append(f"Failed to check OpenShell CLI version: {exc}")

        # 2. Python SDK version & gateway health
        try:
            openshell = _import_openshell()
            report.sdk_version = str(getattr(openshell, "__version__", "unknown"))
            client = self._get_client()
            health = await asyncio.to_thread(client.health)
            report.gateway_version = str(getattr(health, "version", "") or "unknown")
        except ImportError as exc:
            report.errors.append(str(exc))
        except Exception as exc:
            report.errors.append(f"OpenShell gateway health check failed: {exc}")

        # 3. Local Docker image availability (warning only; image may be pulled on create)
        try:
            rc, _out, err = await _run_cli(
                [self.docker_bin, "image", "inspect", config.image],
                timeout_seconds=15.0,
            )
            if rc == 0:
                report.image_present = True
            else:
                report.image_present = False
                report.warnings.append(
                    f"Sandbox image {config.image!r} is not present locally ({err or 'not found'}); "
                    "pull or build it before first sandbox creation to avoid cold-start delays."
                )
        except FileNotFoundError:
            report.warnings.append(
                f"Docker binary {self.docker_bin!r} not found; skipped local image check."
            )
        except Exception as exc:
            report.warnings.append(f"Local image check skipped: {exc}")

        report.ok = len(report.errors) == 0
        return report

    async def get_state(self, name: str, *, workspace: str) -> SandboxState:
        client = self._get_client()
        try:
            ref = await asyncio.to_thread(client.get, name, workspace=workspace)
        except Exception as exc:
            if _is_not_found_error(exc):
                return "missing"
            raise

        status = getattr(ref, "status", None)
        phase = getattr(status, "phase", None)
        if phase == _PHASE_READY:
            return "running"
        if phase in (_PHASE_STOPPED, _PHASE_SUSPENDED):
            return "stopped"
        return "other"

    async def create_sandbox(self, name: str, config: SandboxConfig) -> None:
        client = self._get_client()
        if config.cpu is not None or config.memory is not None:
            policy_yaml = render_policy_yaml(config)
            fd, tmp_name = tempfile.mkstemp(prefix="ah-sandbox-policy-", suffix=".yaml")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(policy_yaml)
                args = self.build_create_cli_args(name, config, tmp_path)
                rc, out, err = await _run_cli(args, timeout_seconds=self.ready_timeout_seconds)
                if rc != 0:
                    raise RuntimeError(f"openshell sandbox create failed (exit {rc}): {err or out}")
            finally:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            await asyncio.to_thread(
                client.wait_ready,
                name,
                workspace=config.workspace,
                timeout_seconds=self.ready_timeout_seconds,
            )
            return

        spec = self._build_sdk_spec(config)
        await asyncio.to_thread(
            client.create_session,
            workspace=config.workspace,
            name=name,
            spec=spec,
        )
        await asyncio.to_thread(
            client.wait_ready,
            name,
            workspace=config.workspace,
            timeout_seconds=self.ready_timeout_seconds,
        )

    async def start_sandbox(self, name: str, *, workspace: str) -> None:
        client = self._get_client()
        await asyncio.to_thread(client.start, name, workspace=workspace)
        await asyncio.to_thread(
            client.wait_ready,
            name,
            workspace=workspace,
            timeout_seconds=self.ready_timeout_seconds,
        )

    async def stop_sandbox(self, name: str, *, workspace: str) -> None:
        client = self._get_client()
        await asyncio.to_thread(client.stop, name, workspace=workspace)
        wait_stopped = getattr(client, "wait_stopped", None)
        if callable(wait_stopped):
            await asyncio.to_thread(
                wait_stopped,
                name,
                workspace=workspace,
                timeout_seconds=self.ready_timeout_seconds,
            )

    async def delete_sandbox(self, name: str, *, workspace: str) -> None:
        client = self._get_client()
        await asyncio.to_thread(client.delete, name, workspace=workspace, allow_missing=True)
        await asyncio.to_thread(
            client.wait_deleted,
            name,
            workspace=workspace,
            timeout_seconds=self.delete_timeout_seconds,
        )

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
        exec_code = code
        if len(code.encode("utf-8")) > MAX_INLINE_CODE_BYTES:
            remote_script = f"/tmp/_ah_exec_{uuid.uuid4().hex[:12]}.py"
            fd, tmp_name = tempfile.mkstemp(prefix="ah-sandbox-exec-", suffix=".py")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(code)
                await self.upload_file(
                    name,
                    tmp_path,
                    remote_script,
                    workspace=workspace,
                    allowed_root="/tmp",
                )
            finally:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            exec_code = (
                "import os, runpy\n"
                f"_p = {remote_script!r}\n"
                "try:\n"
                "    runpy.run_path(_p, run_name='__main__')\n"
                "finally:\n"
                "    try:\n"
                "        os.unlink(_p)\n"
                "    except OSError:\n"
                "        pass\n"
            )

        client = self._get_client()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        started = time.monotonic()
        stream_ref: list[Any] = []
        stop_reading = threading.Event()

        def _safe_put(item: tuple[str, Any]) -> None:
            if loop.is_closed():
                return
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def _worker() -> None:
            try:
                stream = client.exec_stream(
                    name,
                    [python_bin, "-c", exec_code],
                    workspace=workspace,
                    workdir=workdir,
                    timeout_seconds=timeout_seconds,
                )
                stream_ref.append(stream)
                for item in stream:
                    if stop_reading.is_set():
                        break
                    _safe_put(("item", item))
                _safe_put(("done", None))
            except Exception as exc:
                if not stop_reading.is_set():
                    _safe_put(("error", exc))

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_bytes = 0
        stderr_bytes = 0
        stream_cap = max_output_bytes + 1
        capped_truncated = False
        final_exit_code: int | None = None
        final_stdout: str | None = None
        final_stderr: str | None = None
        timed_out = False
        next_heartbeat = started + heartbeat_interval_seconds
        deadline = started + timeout_seconds

        async def _maybe_fire_heartbeat(now_ts: float) -> None:
            nonlocal next_heartbeat
            if on_heartbeat is not None and now_ts >= next_heartbeat:
                elapsed_so_far = now_ts - started
                status_msg = f"running ({elapsed_so_far:.0f}s elapsed)"
                maybe_coro = on_heartbeat(elapsed_so_far, status_msg)
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro
                next_heartbeat = now_ts + heartbeat_interval_seconds

        try:
            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    timed_out = True
                    break

                await _maybe_fire_heartbeat(now)

                wait_slice = remaining
                if on_heartbeat is not None:
                    hb_wait = max(0.05, next_heartbeat - time.monotonic())
                    wait_slice = min(wait_slice, hb_wait)

                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=wait_slice)
                except TimeoutError:
                    now = time.monotonic()
                    if now >= deadline:
                        timed_out = True
                        break
                    await _maybe_fire_heartbeat(now)
                    continue

                if kind == "item":
                    if hasattr(payload, "stream") and hasattr(payload, "data"):
                        raw_data = payload.data
                        data_bytes = (
                            bytes(raw_data)
                            if isinstance(raw_data, (bytes, bytearray))
                            else str(raw_data).encode("utf-8", errors="replace")
                        )
                        if payload.stream == "stderr":
                            if stderr_bytes < stream_cap:
                                keep = data_bytes[: stream_cap - stderr_bytes]
                                stderr_chunks.append(keep)
                                stderr_bytes += len(keep)
                                if len(keep) < len(data_bytes):
                                    capped_truncated = True
                            else:
                                capped_truncated = True
                        else:
                            if stdout_bytes < stream_cap:
                                keep = data_bytes[: stream_cap - stdout_bytes]
                                stdout_chunks.append(keep)
                                stdout_bytes += len(keep)
                                if len(keep) < len(data_bytes):
                                    capped_truncated = True
                            else:
                                capped_truncated = True
                    elif hasattr(payload, "exit_code"):
                        final_exit_code = int(payload.exit_code)
                        if getattr(payload, "stdout", None):
                            final_stdout = str(payload.stdout)
                        if getattr(payload, "stderr", None):
                            final_stderr = str(payload.stderr)
                elif kind == "error":
                    err_msg = str(payload)
                    if "deadline" in err_msg.lower() or "timed out" in err_msg.lower():
                        timed_out = True
                        stderr_chunks.append(err_msg.encode("utf-8", errors="replace"))
                        break
                    raise payload
                elif kind == "done":
                    break
        finally:
            stop_reading.set()
            if stream_ref:
                stream_obj = stream_ref[0]
                for closer_name in ("cancel", "close"):
                    closer = getattr(stream_obj, closer_name, None)
                    if callable(closer):
                        with contextlib.suppress(Exception):
                            closer()

        elapsed = time.monotonic() - started
        if not stdout_chunks and final_stdout:
            stdout_chunks.append(final_stdout.encode("utf-8", errors="replace"))
        if not stderr_chunks and final_stderr:
            stderr_chunks.append(final_stderr.encode("utf-8", errors="replace"))

        if timed_out:
            exit_code = 124
            stderr_chunks.append(f"\nExecution exceeded timeout of {timeout_seconds}s.".encode())
        else:
            exit_code = 0 if final_exit_code is None else final_exit_code

        stdout_text, stderr_text, truncated = _truncate_streams(
            stdout_chunks, stderr_chunks, max_output_bytes
        )
        truncated = truncated or capped_truncated
        recovery_hint = detect_recovery_hint(
            exit_code, stdout_text, stderr_text, timed_out=timed_out
        )
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            elapsed_seconds=round(elapsed, 3),
            truncated=truncated,
            recovery_hint=recovery_hint,
        )

    async def list_files(
        self,
        name: str,
        directory: str,
        *,
        workspace: str,
        python_bin: str,
    ) -> list[SandboxFileInfo]:
        clean_dir = validate_sandbox_subpath(directory, directory, allow_root=True)
        script = _LIST_FILES_SCRIPT_TEMPLATE.format(root_literal=repr(clean_dir))
        result = await self.exec_python(
            name,
            script,
            workspace=workspace,
            python_bin=python_bin,
            timeout_seconds=30,
            max_output_bytes=262_144,
            heartbeat_interval_seconds=30,
        )
        if result.exit_code != 0:
            raise RuntimeError(
                f"Failed to list files in {clean_dir!r} (exit {result.exit_code}): {result.stderr}"
            )
        raw_text = result.stdout.strip()
        if not raw_text:
            return []
        parsed = json.loads(raw_text)
        return [
            SandboxFileInfo(
                path=str(item["path"]),
                size_bytes=int(item["size_bytes"]),
                modified_at=item.get("modified_at"),
            )
            for item in parsed
        ]

    async def ensure_directories(
        self,
        name: str,
        directories: Sequence[str],
        *,
        workspace: str,
        python_bin: str = "/usr/bin/python3",
    ) -> None:
        """Create multiple POSIX directories inside the sandbox in a single batched call."""
        clean_dirs = sorted(
            {validate_sandbox_subpath(d, d, allow_root=True) for d in directories if d and d != "/"}
        )
        if not clean_dirs:
            return
        script = f"import os\nfor d in {clean_dirs!r}:\n    os.makedirs(d, exist_ok=True)\n"
        res = await self.exec_python(
            name,
            script,
            workspace=workspace,
            python_bin=python_bin,
            timeout_seconds=30,
            max_output_bytes=4096,
        )
        if res.exit_code != 0:
            raise RuntimeError(
                f"Failed to create sandbox directories {clean_dirs!r} (exit {res.exit_code}): {res.stderr}"
            )

    async def upload_file(
        self,
        name: str,
        local_path: Path,
        sandbox_path: str,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/data",
    ) -> str:
        resolved_local = Path(local_path).expanduser().resolve()
        if not resolved_local.is_file():
            raise FileNotFoundError(f"Local file does not exist: {resolved_local}")

        normalized_target = validate_sandbox_subpath(sandbox_path, allowed_root)
        args = [
            self.cli_bin,
            "sandbox",
            "upload",
            name,
            str(resolved_local),
            normalized_target,
            "--workspace",
            workspace,
        ]
        rc, out, err = await _run_cli(args, timeout_seconds=120.0)
        if rc != 0:
            parent_dir = posixpath.dirname(normalized_target)
            if parent_dir and parent_dir != "/":
                with contextlib.suppress(Exception):
                    await self.exec_python(
                        name,
                        f"import os; os.makedirs({parent_dir!r}, exist_ok=True)",
                        workspace=workspace,
                        python_bin="/usr/bin/python3",
                        timeout_seconds=15,
                        max_output_bytes=4096,
                    )
                    rc, out, err = await _run_cli(args, timeout_seconds=120.0)
        if rc != 0:
            raise RuntimeError(f"openshell sandbox upload failed (exit {rc}): {err or out}")
        return normalized_target

    async def download_file(
        self,
        name: str,
        sandbox_path: str,
        local_path: Path,
        *,
        workspace: str,
        allowed_root: str = "/sandbox/outputs",
    ) -> Path:
        normalized_source = validate_sandbox_subpath(sandbox_path, allowed_root)
        clean_root = validate_sandbox_subpath(allowed_root, allowed_root, allow_root=True)
        verify_script = _VERIFY_REGULAR_FILE_SCRIPT_TEMPLATE.format(
            target_literal=repr(normalized_source),
            root_literal=repr(clean_root),
        )
        check = await self.exec_python(
            name,
            verify_script,
            workspace=workspace,
            python_bin="/usr/bin/python3",
            timeout_seconds=15,
            max_output_bytes=4096,
        )
        if check.exit_code == 3:
            raise ValueError(
                f"Refusing to download {normalized_source!r}: target is a symlink or not a regular file."
            )
        if check.exit_code == 4:
            raise ValueError(
                f"Refusing to download {normalized_source!r}: resolved target escapes {clean_root!r}."
            )
        if check.exit_code != 0:
            raise RuntimeError(
                f"Failed to verify sandbox file {normalized_source!r} before download "
                f"(exit {check.exit_code}): {check.stderr or check.stdout}"
            )

        resolved_local = Path(local_path).expanduser().resolve()
        resolved_local.parent.mkdir(parents=True, exist_ok=True)
        args = [
            self.cli_bin,
            "sandbox",
            "download",
            name,
            normalized_source,
            str(resolved_local),
            "--workspace",
            workspace,
        ]
        rc, out, err = await _run_cli(args, timeout_seconds=120.0)
        if rc != 0:
            raise RuntimeError(f"openshell sandbox download failed (exit {rc}): {err or out}")
        return resolved_local

    async def add_egress_endpoint(
        self,
        name: str,
        host: str,
        *,
        port: int = 443,
        workspace: str,
        binaries: Sequence[str] | None = None,
    ) -> None:
        args = self.build_policy_update_cli_args(
            name,
            host,
            port=port,
            workspace=workspace,
            binaries=binaries,
        )
        rc, out, err = await _run_cli(args, timeout_seconds=120.0)
        if rc != 0:
            raise RuntimeError(f"openshell policy update failed (exit {rc}): {err or out}")


__all__ = [
    "MAX_INLINE_CODE_BYTES",
    "OpenShellBackend",
    "detect_recovery_hint",
    "render_policy_yaml",
]
