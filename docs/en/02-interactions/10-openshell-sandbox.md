# 10. Isolated Python Sandbox (OpenShell)

`agno_harness.sandbox` gives agents an isolated, per-session Python analytics environment backed by [OpenShell](https://github.com/NVIDIA/OpenShell). It keeps heavy data crunching (DuckDB, PyArrow, Pandas, Matplotlib, OpenPyXL) out of the host process while enforcing strict filesystem and network boundaries.

Install the optional extra:

```bash
uv add "agno-harness[sandbox]"
```

`import agno_harness` never imports `openshell` eagerly; the SDK is loaded only when `OpenShellBackend` talks to a gateway.

---

## 1. Modes: `compute-only` vs `scoped-egress`

### `compute-only` (default, fail-closed)

Outbound network access is completely disabled. Host code or business tools stage files into `/sandbox/data/` via `stage_file(...)`, the agent analyzes them offline and writes deliverables to `/sandbox/outputs/`, and `export_artifact(...)` downloads approved outputs back to the host artifact directory.

```python
from agno.agent import Agent
from agno_harness import (
    AgentRuntime,
    OpenShellBackend,
    OpenShellSandboxToolkit,
    SandboxBridgeModule,
    SandboxConfig,
    SandboxMode,
    SandboxSessionManager,
)

config = SandboxConfig(
    mode=SandboxMode.COMPUTE_ONLY,
    cpu="2",
    memory="2Gi",
    idle_stop_seconds=900,
)
backend = OpenShellBackend()
sessions = SandboxSessionManager(config, backend)
sandbox_toolkit = OpenShellSandboxToolkit(
    sessions,
    artifact_root_dir="data/artifacts/{thread_id}",
)

agent = Agent(
    name="DataAnalyst",
    model=model(),
    tools=[sandbox_toolkit],
)
runtime = AgentRuntime(agent=agent)
runtime.register_module(SandboxBridgeModule())

# Host-side staging before or during a session (not exposed as an LLM tool):
await sandbox_toolkit.stage_file("uploads/sales_q1.csv", user_id="u1", thread_id="t1")
```

All mode/policy fields use Python 3.11+ `StrEnum`s (`SandboxMode`, `DynamicEgressPolicy`, `EndpointAccess`, `EndpointEnforcement`, `WorkspaceSyncMode`) and remain 100% compatible with plain string inputs and JSON serialization.

In `compute-only` mode, `SandboxConfig` rejects non-empty `providers`, non-empty `allowed_endpoints`, or `allow_dynamic_egress != DynamicEgressPolicy.OFF` at construction time.

### `scoped-egress`

Allow controlled outbound HTTPS access only to explicit endpoints (and optional credential providers), with optional human-approved dynamic read-only domains:

```python
from agno_harness import (
    DynamicEgressPolicy,
    EndpointAccess,
    EndpointRule,
    SandboxConfig,
    SandboxMode,
)

config = SandboxConfig(
    mode=SandboxMode.SCOPED_EGRESS,
    providers=["analytics-api"],
    allowed_endpoints=[
        EndpointRule(
            host="api.example.com",
            port=443,
            protocol="rest",
            access=EndpointAccess.READ_ONLY,
        ),
    ],
    allow_dynamic_egress=DynamicEgressPolicy.HITL,  # OFF | HITL | AUTO
)
```

### Host Workspace Incremental Auto-Sync & Large Scripts

When pairing `OpenShellSandboxToolkit` with `WorkspaceToolkit` or other host-side Agno tools, opt in to incremental workspace syncing via `host_workspace_dir` and `workspace_sync`:

```python
from agno_harness import OpenShellSandboxToolkit, WorkspaceSyncMode

sandbox_toolkit = OpenShellSandboxToolkit(
    sessions,
    host_workspace_dir="workspaces/{user_id}/{thread_id}",
    workspace_sync=WorkspaceSyncMode.READ_WRITE,  # OFF | READ_ONLY | READ_WRITE
)
```

- **Fail-closed**: Enabling `workspace_sync` without `host_workspace_dir` raises `ValueError`.
- **Minimal LLM tool surface**: `OpenShellSandboxToolkit` registers strictly `run_python_in_sandbox` and `export_artifact` (plus conditional `request_egress_domain` only when `SCOPED_EGRESS` and dynamic egress are enabled). Agents inspect `/sandbox/workspace`, `/sandbox/data`, and `/sandbox/outputs` directly inside `run_python_in_sandbox` (via `Path.rglob`, `ls`/`head`/`wc -l`, or `duckdb`/`pandas` previews) in one round-trip, while `WorkspaceToolkit` handles host workspace reads.
- **Incremental Sync-IN (`READ_ONLY` & `READ_WRITE`)**: Before `run_python_in_sandbox`, only new or changed files under `host_workspace_dir` (including nested subdirectories) are uploaded to `/sandbox/workspace/`, and newly synced paths (up to 20) are returned in `run_python_in_sandbox`'s `synced_workspace_files` field. Secret files (`.env*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `credentials`, `credentials.json`, `.npmrc`, `.pypirc`, `.netrc`, `.pgpass`, `.envrc`, `*.tfvars`, `*.tfstate*`, while allowing `.env.example`/`.env.sample`), credential/VCS/cache folders (`.ssh`, `.aws`, `.gnupg`, `.kube`, `.git`, `.venv`, `node_modules`, `__pycache__`), all file and directory symlinks, and files exceeding `workspace_max_file_bytes` / `workspace_max_total_bytes` are automatically excluded. If a sandbox is recreated, its sync snapshot resets automatically.
- **Opt-in `.env` syncing & Scoped Key Allowlist (`workspace_allow_dotenv=True`, `workspace_dotenv_allowed_keys`)**: Defaults to `False` (fail-closed) and logs a warning when enabled. If a workflow genuinely needs specific `.env` variables inside the sandbox, pass `workspace_allow_dotenv=True` together with `workspace_dotenv_allowed_keys` (on `SandboxConfig` or `OpenShellSandboxToolkit`, where the toolkit argument overrides config). When `workspace_dotenv_allowed_keys` is set, host `.env` / `.env.*` files are parsed on the host and only allowlisted keys are synthesized and uploaded — non-allowlisted secrets never enter the sandbox. Always pair this with least-privilege read-only API keys plus `SandboxMode.SCOPED_EGRESS` endpoint allowlists:

```python
from agno_harness import OpenShellSandboxToolkit, SandboxConfig, SandboxMode, WorkspaceSyncMode

config = SandboxConfig(
    mode=SandboxMode.SCOPED_EGRESS,
    workspace_dotenv_allowed_keys=("PUBLIC_API_BASE", "ANALYTICS_READONLY_TOKEN"),
)
sandbox_toolkit = OpenShellSandboxToolkit(
    sessions,
    host_workspace_dir="workspaces/{user_id}/{thread_id}",
    workspace_sync=WorkspaceSyncMode.READ_WRITE,
    workspace_allow_dotenv=True,
    # Optional per-toolkit override of config.workspace_dotenv_allowed_keys:
    workspace_dotenv_allowed_keys=("ANALYTICS_READONLY_TOKEN",),
)
```

- **Incremental Sync-OUT (`READ_WRITE` only) & Output Secret Guard**: After `run_python_in_sandbox`, new or modified files written under `/sandbox/outputs/` (including nested subdirectories, capped by `workspace_max_file_bytes` / `workspace_max_total_bytes` and skipping symlinks) are downloaded to `{host_workspace_dir}/outputs/` (and `outputs/` is skipped during Sync-IN to prevent feedback loops). Both `export_artifact` and Sync-OUT block credential filenames/paths (`.env*`, private keys, `.ssh/`, `.aws/`, `.gnupg/`, `.kube/`, `*.tfvars`, `*.tfstate*`, etc.) and reject sandbox-side symlinks. When `redact_output=True` (the default), files are downloaded atomically through a private `0o600` temp file and `SecretRedactor` scans all non-binary UTF-8 deliverables (`<= 5 MiB`, skipping only binary container formats like images/PDF/Office/archives/Parquet/DuckDB) as well as tool `stdout`, `stderr`, `recovery_hint`, and error messages before returning results or emitting `sandbox.exec.finished`. Pass `redact_secrets=[...]` to register additional literal secrets (automatically covering Base64 and URL-encoded variants); non-trivial values from synced `.env*` files are harvested per sandbox and retained until sandbox recreation. Because binary deliverables, non-UTF-8 files, and files exceeding `5 MiB` cannot be text-redacted without risking corruption, treat output redaction as defense-in-depth and prefer OpenShell gateway credential providers as the primary secret isolation boundary.
- **Large Python scripts (> 24 KiB)**: `OpenShellBackend.exec_python` transparently uploads scripts exceeding 24 KiB to a temporary file under `/tmp` and runs them via `runpy.run_path` (cleaning up afterwards), avoiding OpenShell gRPC's 32 KiB command-argument limit with zero overhead for smaller scripts.

- Start `sessions.start_reaper(interval_seconds=60.0)` during app startup and `await sessions.stop_reaper()` on shutdown to automatically stop idle sandboxes while keeping `/sandbox/data` and `/sandbox/outputs` intact across wake-ups.
- Register `SandboxBridgeModule()` on `AgentRuntime` so long-running executions stream `sandbox.exec.started`, `sandbox.exec.heartbeat`, `sandbox.exec.finished`, `sandbox.artifact.exported`, and `sandbox.egress.updated` custom events over AG-UI.

---

## 2. Ubuntu OpenShell Setup & Proxy Drop-In

On an Ubuntu host running Docker and the OpenShell CLI/gateway:

```python
# Verify CLI, SDK, gateway health, and image presence from Python:
report = await backend.preflight_check(config)
assert report.ok, report.errors
```

If your host sits behind a corporate or local HTTP proxy, configure a systemd drop-in for the OpenShell gateway (or Docker daemon) so container image pulls and proxied egress route cleanly:

```ini
# /etc/systemd/system/openshell-gateway.service.d/http-proxy.conf
[Service]
Environment="HTTP_PROXY=http://127.0.0.1:7890"
Environment="HTTPS_PROXY=http://127.0.0.1:7890"
Environment="NO_PROXY=localhost,127.0.0.1,::1,.local,.internal"
```

Then reload and restart the service:

```bash
sudo systemctl daemon-reload
sudo systemctl restart openshell-gateway
```

---

## 3. Official 3-Tier Sandbox Images & Custom Extensions

All three official images are built from a single multi-target [`resources/templates/sandbox/Dockerfile`](../../../resources/templates/sandbox/Dockerfile) (without `pip` or `uv` in any runtime stage):

| Tier | Image tag | Approx. size | Preset | Included stack |
|---|---|---|---|---|
| `slim` | `ghcr.io/brikerman/agno-harness-sandbox:slim` | ~195 MB | `SandboxConfig.slim_preset()` | Python 3.12, `httpx`, `requests`, `beautifulsoup4`, `lxml`, `openpyxl`, `pydantic`, `pyyaml`, `orjson` |
| `analytics` | `ghcr.io/brikerman/agno-harness-sandbox:latest` | ~870 MB | `SandboxConfig()` | `slim` + `duckdb`, `pyarrow`, `pandas`, `numpy`, `matplotlib`, `pillow`, `scipy`, `fonts-wqy-zenhei`, `MPLBACKEND=Agg` |
| `office` | `ghcr.io/brikerman/agno-harness-sandbox:office` | ~2.5 GB | `SandboxConfig.office_preset()` | `analytics` + Node.js 22 (`NODE_PATH=/usr/local/lib/node_modules` with `pptxgenjs`, `sharp`), `python-pptx`, Playwright Chromium (`/usr/local/share/pw-browsers`), LibreOffice Impress, `poppler-utils`, `fonts-noto-cjk`, `markitdown`, `pdfplumber` |

```python
from agno_harness import SandboxConfig

slim_cfg = SandboxConfig.slim_preset()
analytics_cfg = SandboxConfig()  # default :latest
office_cfg = SandboxConfig.office_preset()  # cpu="4", memory="4Gi", /var RO, /usr/bin/node
```

### Extending the Sandbox Image with `uv`

`uv` and `pip` are intentionally omitted from all runtime images for fail-closed supply-chain isolation, and `/opt/analytics-venv` is mounted read-only under Landlock so sandboxed code cannot mutate its own environment at runtime.

To add domain-specific Python packages on top of `:slim`, `:latest`, or `:office` without leaving `uv` behind in the final image, mount the `uv` binary transiently during `docker build`:

```dockerfile
FROM ghcr.io/astral-sh/uv:0.7 AS uv-bin
FROM ghcr.io/brikerman/agno-harness-sandbox:latest

USER root
RUN --mount=from=uv-bin,source=/uv,target=/usr/local/bin/uv \
    uv pip install --python /opt/analytics-venv/bin/python --no-cache \
      scikit-learn jieba && \
    chmod -R a+rX /opt/analytics-venv
USER sandbox
```

If you are building behind a PyPI mirror, add `--default-index https://your-mirror/simple` to `uv pip install`. Then configure `SandboxConfig` with your image tag and advertise the extra packages so the agent's system prompt knows they are available:

```python
from agno_harness import DEFAULT_PREINSTALLED_PACKAGES, SandboxConfig

config = SandboxConfig(
    image="your-registry/custom-sandbox:v1",
    preinstalled_packages=[*DEFAULT_PREINSTALLED_PACKAGES, "scikit-learn", "jieba"],
)
```

---

## 4. Zero-Plaintext Credential Providers & Dynamic Egress (HITL)

### Zero-plaintext credential injection

Never pass API keys or secrets into sandbox environment variables or code prompts. Instead, register a named provider on the OpenShell gateway so the proxy injects headers on outbound requests matching your allowlisted endpoint.

For APIs requiring HTTP Basic Auth, pre-encode the credential once on the host and attach it as an `Authorization` header in the provider configuration:

```bash
BASIC_TOKEN=$(printf '%s:%s' "$API_KEY" "$API_SECRET" | base64 -w 0)

openshell provider create analytics-api \
  --type generic \
  --header "Authorization: Basic ${BASIC_TOKEN}"
```

Attach `providers=["analytics-api"]` in `SandboxConfig(mode="scoped-egress", ...)`. Inside the sandbox, Python sends normal requests to the allowed host without ever seeing the raw secret.

> **Important:** Do **not** duplicate a `host:port` that is already declared on an attached OpenShell provider inside `allowed_endpoints`. OpenShell automatically composes each attached provider's endpoints as `_provider_<name>`, and listing the same `host:port` again in `allowed_endpoints` fails policy validation with an endpoint overlap error. Reserve `allowed_endpoints` for non-provider hosts only.

### Dynamic read-only egress with HITL

When `mode="scoped-egress"` and `allow_dynamic_egress="hitl"`:

1. `OpenShellSandboxToolkit` exposes `request_egress_domain(host, reason)` and marks it with `requires_confirmation_tools=["request_egress_domain"]`.
2. Agno pauses the run (`RunPaused`) so the user approves or rejects the domain in the UI.
3. Even after approval (or in `"auto"` mode), `EgressGuard` validates the hostname syntactically and resolves DNS before calling `openshell policy update --add-endpoint <host>:443:read-only:rest:enforce --wait`. Raw IP literals, wildcards, `localhost`, internal suffixes (`.local`, `.internal`, `.lan`, `.home`, `.corp`, `.arpa`), RFC1918, loopback, link-local (`169.254.169.254`), and CGNAT (`100.64.0.0/10`) targets are always blocked.
4. Policy updates apply live to the running sandbox without restarting it or losing files in `/sandbox/data`.
