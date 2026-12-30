"""Prompt instructions builder for sandbox-enabled agents."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from .config import DynamicEgressPolicy, SandboxConfig, SandboxMode, WorkspaceSyncMode


def build_sandbox_instructions(
    config: SandboxConfig,
    *,
    workspace_sync: WorkspaceSyncMode
    | Literal["off", "read-only", "read-write"] = WorkspaceSyncMode.OFF,
    workspace_sandbox_dir: str = "/sandbox/workspace",
    workspace_allow_dotenv: bool = False,
    workspace_dotenv_allowed_keys: Sequence[str] | None = None,
) -> str:
    """Render concise, actionable system instructions for the sandbox toolkit."""
    sync_mode = WorkspaceSyncMode(workspace_sync)
    packages = ", ".join(config.preinstalled_packages)
    lines: list[str] = [
        "## Isolated Python Analytics Sandbox",
        "",
        f"- **Mode**: `{config.mode}`",
        f"- **Persisted datasets directory**: `{config.data_dir}` (survives across turns and idle stop/start)",
        f"- **Exportable deliverables directory**: `{config.outputs_dir}` (only files under this directory can be exported via `export_artifact`)",
        f"- **Python runtime**: `{config.python_bin}`",
        f"- **Preinstalled packages**: {packages}",
        "- **No runtime package installation**: `pip` and `uv` are not available inside the sandbox. Do not attempt to install packages at runtime.",
        "",
    ]

    if config.mode == SandboxMode.COMPUTE_ONLY:
        lines.extend(
            [
                "### Network Policy (`compute-only`)",
                "- Outbound network access is completely disabled. Analyze files already staged in "
                f"`{config.data_dir}` or inputs provided by host tools.",
                "",
            ]
        )
    else:
        endpoints = (
            ", ".join(f"{r.host}:{r.port} ({r.access})" for r in config.allowed_endpoints)
            if config.allowed_endpoints
            else "none pre-configured"
        )
        providers = ", ".join(config.providers) if config.providers else "none"
        lines.extend(
            [
                "### Network Policy (`scoped-egress`)",
                f"- Allowed endpoints: {endpoints}",
                f"- Attached credential providers: {providers} (credentials are injected by the gateway proxy; never print or hardcode secrets).",
            ]
        )
        if config.allow_dynamic_egress != DynamicEgressPolicy.OFF:
            approval = (
                "requires user confirmation before taking effect"
                if config.allow_dynamic_egress == DynamicEgressPolicy.HITL
                else "is validated automatically against public-domain SSRF rules"
            )
            lines.append(
                f"- Dynamic read-only egress: enabled (`{config.allow_dynamic_egress}`). "
                f"Call `request_egress_domain(host, reason)` if you need read-only HTTPS access to a public domain ({approval})."
            )
        lines.append("")

    # Security & Secret Handling (always emitted for both compute-only and scoped-egress)
    security_lines: list[str] = ["### Security & Secret Handling"]
    if config.mode == SandboxMode.COMPUTE_ONLY:
        security_lines.append(
            "- **Offline computation only**: Use this sandbox strictly for offline computation on staged/provided data — do not attempt external data fetching."
        )
    if config.mode == SandboxMode.SCOPED_EGRESS or workspace_allow_dotenv:
        security_lines.append(
            "- **No secret disclosure**: Strictly forbid probing or inspecting `os.environ`, `/proc/*/environ`, `.env*` files, private keys, or credentials for disclosure."
        )
        security_lines.append(
            f"- **No secret exfiltration**: Strictly forbid printing, base64/hex/URL-encoding, writing to `{config.outputs_dir}`, or transmitting any secrets or environment variables over stdout/stderr, exported artifacts, or network."
        )
    else:
        security_lines.append(
            "- **No secret or environment probing**: Strictly forbid probing, reading, printing, base64/hex/URL-encoding, or exporting any environment variables (`os.environ`), `/proc/*/environ`, `.env*` files, private keys, or credentials."
        )
        security_lines.append(
            f"- **Artifact hygiene**: Never write secrets, credential material, or `.env*` files into `{config.outputs_dir}/`, and never attempt to export credential files via `export_artifact`."
        )
    security_lines.append("")
    lines.extend(security_lines)

    if sync_mode != WorkspaceSyncMode.OFF:
        if workspace_allow_dotenv:
            if workspace_dotenv_allowed_keys is not None:
                allowed_list = (
                    ", ".join(f"`{k}`" for k in workspace_dotenv_allowed_keys)
                    if workspace_dotenv_allowed_keys
                    else "none"
                )
                dotenv_note = (
                    f"only allowlisted `.env` keys ({allowed_list}) are synced; all other secrets and VCS/cache directories are excluded — "
                    f"synced `.env` values strictly must not be printed, encoded, written to `{config.outputs_dir}`, or exported"
                )
            else:
                dotenv_note = (
                    "`.env*` files are synced while keys/certificates and VCS/cache directories are excluded — "
                    f"synced `.env*` contents strictly must not be printed, encoded, written to `{config.outputs_dir}`, or exported"
                )
        else:
            dotenv_note = "secrets, `.env*` files, and VCS/cache directories are excluded"

        sync_lines = [
            f"### Host Workspace Auto-Sync (`{sync_mode}`)",
            f"- Host workspace files are incrementally synced into `{workspace_sandbox_dir}/` before every `run_python_in_sandbox` call ({dotenv_note}). Newly synced paths are returned in `synced_workspace_files`.",
            f"- Inspect synced files and schemas directly inside `run_python_in_sandbox` (e.g. `Path('{workspace_sandbox_dir}').rglob('*')`, `head`/`ls`/`wc -l`, `duckdb`/`pandas` previews) in one round-trip.",
        ]
        if sync_mode == WorkspaceSyncMode.READ_WRITE:
            sync_lines.append(
                f"- Files written under `{config.outputs_dir}/` are automatically synced back to the host workspace `outputs/` directory after `run_python_in_sandbox`."
            )
        sync_lines.append("")
        lines.extend(sync_lines)

    lines.extend(
        [
            "### Two-Phase Analytics SOP",
            f"1. **Phase 1 — Persist & Profile**: Save raw fetched or staged datasets under `{config.data_dir}/` "
            "(prefer Parquet or DuckDB for large datasets instead of re-parsing huge JSON/CSV repeatedly). "
            f"Write a compact `{config.data_dir}/manifest.json` summarizing row count, byte size, one exact sample record's nested structure, null rates per column, and automated/bot traffic share when applicable. "
            "Print only compact summary tables/JSON to stdout so output stays well within truncation limits.",
            "2. **Phase 2 — Resilient Analysis & Export**: Write analysis code against the verified schema from `manifest.json` "
            "(always parse timestamps defensively with `pd.to_datetime(..., errors='coerce')`, handle missing values explicitly, and guard divisions by zero). "
            "Note that DuckDB 2.x removed `Relation.fetchone()`; prefer `.fetchall()`, `.limit(1).fetchall()`, or `.df()`. "
            f"Write final charts, spreadsheets, or reports to `{config.outputs_dir}/`, then call `export_artifact` to deliver each artifact to the user.",
            "3. **Follow-up Turns**: Inspect existing files and schemas directly inside `run_python_in_sandbox` in one round-trip "
            f"(e.g. `Path('{config.data_dir}').rglob('*')`, `ls`/`head`/`wc -l`, `duckdb`/`pandas` previews) and reuse persisted datasets in `{config.data_dir}/` offline instead of re-fetching upstream data.",
        ]
    )

    pkg_set = {pkg.lower() for pkg in config.preinstalled_packages}
    is_office = (
        ":office" in config.image.lower() or "pptxgenjs" in pkg_set or "python-pptx" in pkg_set
    )
    if is_office:
        lines.extend(
            [
                "",
                "### Office & Document Runtime",
                "- Preinstalled office tools: `python-pptx`, `markitdown`, `pdfplumber`, Playwright Chromium (`PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/pw-browsers`), LibreOffice Impress (`soffice --headless --norestore -env:UserInstallation=file:///tmp/lo_qa`), `pdftoppm`, and Node.js (`/usr/bin/node` with `NODE_PATH=/usr/local/lib/node_modules` providing `pptxgenjs` and `sharp`).",
                "- When launching headless Chromium inside the sandbox, pass `--no-sandbox --no-zygote --single-process --disable-gpu --disable-dev-shm-usage`.",
                f"- Write final presentations, PDFs, or preview PNGs under `{config.outputs_dir}/` and deliver them via `export_artifact`.",
            ]
        )

    return "\n".join(lines)


__all__ = ["build_sandbox_instructions"]
