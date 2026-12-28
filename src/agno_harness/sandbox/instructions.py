"""Prompt instructions builder for sandbox-enabled agents."""

from __future__ import annotations

from .config import SandboxConfig


def build_sandbox_instructions(config: SandboxConfig) -> str:
    """Render concise, actionable system instructions for the sandbox toolkit."""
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

    if config.mode == "compute-only":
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
        if config.allow_dynamic_egress != "off":
            approval = (
                "requires user confirmation before taking effect"
                if config.allow_dynamic_egress == "hitl"
                else "is validated automatically against public-domain SSRF rules"
            )
            lines.append(
                f"- Dynamic read-only egress: enabled (`{config.allow_dynamic_egress}`). "
                f"Call `request_egress_domain(host, reason)` if you need read-only HTTPS access to a public domain ({approval})."
            )
        lines.append("")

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
            "3. **Follow-up Turns**: Always call `list_sandbox_files` first and reuse persisted datasets in "
            f"`{config.data_dir}/` offline instead of re-fetching upstream data.",
        ]
    )
    return "\n".join(lines)


__all__ = ["build_sandbox_instructions"]
