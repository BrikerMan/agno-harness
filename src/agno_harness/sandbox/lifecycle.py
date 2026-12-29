"""Per-session sandbox lifecycle, idle reaping, and host-side file staging."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path

from ..runtime.scope import current_scope
from .config import SandboxConfig
from .naming import make_sandbox_name, validate_sandbox_subpath
from .protocol import SandboxBackend

logger = logging.getLogger(__name__)


class SandboxSessionManager:
    """Coordinate sandbox creation, reuse, idle stop, wake-up, and cleanup per session."""

    def __init__(
        self,
        config: SandboxConfig,
        backend: SandboxBackend,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.backend = backend
        self._clock = clock
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._tracked: set[str] = set()
        self._last_active: dict[str, float] = {}
        self._active_counts: dict[str, int] = {}
        self._generations: dict[str, int] = {}
        self._reaper_task: asyncio.Task[None] | None = None

    def generation(self, name: str) -> int:
        """Return the creation generation counter for ``name`` (bumps on create/delete)."""
        return self._generations.get(name, 0)

    def _resolve_identity(
        self,
        user_id: str | None = None,
        thread_id: str | None = None,
    ) -> tuple[str, str]:
        scope = current_scope()
        resolved_user = user_id
        resolved_thread = thread_id
        if resolved_user is None and scope is not None:
            resolved_user = scope.user_id
        if resolved_thread is None and scope is not None:
            resolved_thread = scope.thread_id
        return (resolved_user or "default", resolved_thread or "default")

    def sandbox_name(
        self,
        *,
        user_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        """Compute the deterministic sandbox name for the current or explicit session."""
        uid, tid = self._resolve_identity(user_id=user_id, thread_id=thread_id)
        return make_sandbox_name(self.config.namespace, uid, tid)

    def _lock_for(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[name] = lock
        return lock

    def touch(self, name: str) -> None:
        """Record recent activity for ``name`` to defer idle stopping."""
        self._last_active[name] = self._clock()

    @contextlib.contextmanager
    def mark_active(self, name: str) -> Iterator[None]:
        """Track an in-flight execution on ``name`` so the idle reaper never stops it."""
        self._active_counts[name] = self._active_counts.get(name, 0) + 1
        self.touch(name)
        try:
            yield
        finally:
            remaining = self._active_counts.get(name, 0) - 1
            if remaining <= 0:
                self._active_counts.pop(name, None)
            else:
                self._active_counts[name] = remaining
            self.touch(name)

    def is_active(self, name: str) -> bool:
        """Return True while one or more executions are currently in flight on ``name``."""
        return self._active_counts.get(name, 0) > 0

    async def ensure_ready(
        self,
        *,
        user_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        """Ensure the session's sandbox exists and is running, creating or starting it as needed."""
        name = self.sandbox_name(user_id=user_id, thread_id=thread_id)
        lock = self._lock_for(name)
        async with lock:
            state = await self.backend.get_state(name, workspace=self.config.workspace)
            if state == "missing":
                await self.backend.create_sandbox(name, self.config)
                self._generations[name] = self._generations.get(name, 0) + 1
            elif state == "stopped":
                await self.backend.start_sandbox(name, workspace=self.config.workspace)
            elif state == "running":
                pass
            else:
                raise RuntimeError(
                    f"Sandbox {name!r} is in unexpected state {state!r}; cannot ensure readiness."
                )
            self._tracked.add(name)
            self._last_active[name] = self._clock()
            return name

    async def stage_file(
        self,
        local_path: str | Path,
        dest_name: str | None = None,
        *,
        user_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        """Upload a local host file into the session sandbox's ``data_dir``.

        This is the host-side entry point used by applications and business tools
        (especially in ``compute-only`` mode) to stage CSV, Excel, Parquet, or JSON
        datasets for isolated analysis.
        """
        src = Path(local_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Cannot stage missing local file: {src}")

        target_rel = dest_name if dest_name is not None else src.name
        sandbox_path = validate_sandbox_subpath(target_rel, self.config.data_dir)
        name = await self.ensure_ready(user_id=user_id, thread_id=thread_id)
        with self.mark_active(name):
            uploaded = await self.backend.upload_file(
                name,
                src,
                sandbox_path,
                workspace=self.config.workspace,
                allowed_root=self.config.data_dir,
            )
        return uploaded

    async def stop_idle_sandboxes(self) -> list[str]:
        """Stop tracked sandboxes idle longer than ``config.idle_stop_seconds``."""
        if self.config.idle_stop_seconds <= 0:
            return []

        now = self._clock()
        candidates = [
            name
            for name, last_ts in list(self._last_active.items())
            if (now - last_ts) >= self.config.idle_stop_seconds and not self.is_active(name)
        ]
        stopped: list[str] = []
        for name in candidates:
            lock = self._lock_for(name)
            async with lock:
                if self.is_active(name):
                    continue
                last_ts = self._last_active.get(name)
                if last_ts is None or (self._clock() - last_ts) < self.config.idle_stop_seconds:
                    continue
                state = await self.backend.get_state(name, workspace=self.config.workspace)
                if state == "running":
                    await self.backend.stop_sandbox(name, workspace=self.config.workspace)
                    stopped.append(name)
                self._last_active.pop(name, None)
        return stopped

    def start_reaper(self, interval_seconds: float = 60.0) -> asyncio.Task[None]:
        """Start a background reaper task that periodically stops idle sandboxes."""
        if self._reaper_task is not None and not self._reaper_task.done():
            return self._reaper_task

        async def _loop() -> None:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    await self.stop_idle_sandboxes()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Error while stopping idle sandboxes")

        self._reaper_task = asyncio.create_task(_loop(), name="sandbox-idle-reaper")
        return self._reaper_task

    async def stop_reaper(self) -> None:
        """Stop the background idle reaper task if running."""
        task = self._reaper_task
        self._reaper_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def cleanup(self, session_key: str) -> None:
        """Delete a single sandbox and remove its session tracking state."""
        lock = self._lock_for(session_key)
        async with lock:
            await self.backend.delete_sandbox(session_key, workspace=self.config.workspace)
            self._last_active.pop(session_key, None)
            self._active_counts.pop(session_key, None)
            self._tracked.discard(session_key)
            self._generations[session_key] = self._generations.get(session_key, 0) + 1

    async def cleanup_all(self) -> list[str]:
        """Delete all tracked sandboxes and clear tracking state."""
        names = sorted(self._tracked | set(self._last_active))
        for name in names:
            await self.cleanup(name)
        return names


__all__ = ["SandboxSessionManager"]
