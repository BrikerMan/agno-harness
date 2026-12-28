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
    SandboxSessionManager,
)

config = SandboxConfig(
    mode="compute-only",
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
runtime = AgentRuntime(agent=agent, modules=[SandboxBridgeModule()])

# Host-side staging before or during a session (not exposed as an LLM tool):
await sandbox_toolkit.stage_file("uploads/sales_q1.csv", user_id="u1", thread_id="t1")
```

In `compute-only` mode, `SandboxConfig` rejects non-empty `providers`, non-empty `allowed_endpoints`, or `allow_dynamic_egress != "off"` at construction time.

### `scoped-egress`

Allow controlled outbound HTTPS access only to explicit endpoints (and optional credential providers), with optional human-approved dynamic read-only domains:

```python
from agno_harness import EndpointRule, SandboxConfig

config = SandboxConfig(
    mode="scoped-egress",
    providers=["analytics-api"],
    allowed_endpoints=[
        EndpointRule(host="api.example.com", port=443, protocol="rest", access="read-only"),
    ],
    allow_dynamic_egress="hitl",  # "off" | "hitl" | "auto"
)
```

- Start `sessions.start_reaper(interval_seconds=60.0)` during app startup and `await sessions.stop_reaper()` on shutdown to automatically stop idle sandboxes while keeping `/sandbox/data` and `/sandbox/outputs` intact across wake-ups.
- Register `SandboxBridgeModule()` on `AgentRuntime` so long-running executions stream `sandbox.exec.started`, `sandbox.exec.heartbeat`, `sandbox.exec.finished`, `sandbox.artifact.exported`, and `sandbox.egress.updated` custom events over AG-UI.

---

## 2. Ubuntu OpenShell Setup & Proxy Drop-In

On an Ubuntu host running Docker and the OpenShell CLI/gateway:

```bash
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
| `slim` | `ghcr.io/brikerman/agno-harness-sandbox:slim` | ~250 MB | `SandboxConfig.slim_preset()` | Python 3.12, `httpx`, `requests`, `beautifulsoup4`, `lxml`, `openpyxl`, `pydantic`, `pyyaml`, `orjson` |
| `analytics` | `ghcr.io/brikerman/agno-harness-sandbox:latest` | ~1.5 GB | `SandboxConfig()` | `slim` + `duckdb`, `pyarrow`, `pandas`, `numpy`, `matplotlib`, `pillow`, `scipy`, `fonts-wqy-zenhei`, `MPLBACKEND=Agg` |
| `office` | `ghcr.io/brikerman/agno-harness-sandbox:office` | ~4.2 GB | `SandboxConfig.office_preset()` | `analytics` + Node.js 22, `pptxgenjs`, `sharp`, `python-pptx`, Playwright Chromium (`/usr/local/share/pw-browsers`), LibreOffice Impress, `poppler-utils`, `fonts-noto-cjk`, `markitdown`, `pdfplumber` |

```python
from agno_harness import SandboxConfig

slim_cfg = SandboxConfig.slim_preset()
analytics_cfg = SandboxConfig()  # default :latest
office_cfg = SandboxConfig.office_preset()  # cpu="4", memory="4Gi", /var RO, /usr/bin/node
```

To add domain-specific packages without rebuilding from scratch, extend any tier with a two-stage `Dockerfile`:

```dockerfile
FROM ghcr.io/astral-sh/uv:0.7 AS uv-bin
FROM ghcr.io/brikerman/agno-harness-sandbox:latest AS builder

USER root
COPY --from=uv-bin /uv /usr/local/bin/uv
RUN uv pip install --python /opt/analytics-venv/bin/python --no-cache \
        scikit-learn statsmodels

FROM ghcr.io/brikerman/agno-harness-sandbox:latest
COPY --from=builder /opt/analytics-venv /opt/analytics-venv
```

Point `SandboxConfig(image="your-registry/analytics-sandbox:1.0")` at your custom image and append the extra package names to `preinstalled_packages` so the agent knows they are available.

---

## 4. Native-Editable PPTX Engine & Visual QA (`:office`)

The `:office` image ships a 100% per-element native-editable PPTX pipeline at `/usr/local/share/agno-sandbox/pptx/` that never flattens slides into static screenshots:

1. **HTML/CSS Authoring (`1280x720`)**: The agent writes `section.slide` pages using semantic attributes: `data-bg-img="1"` (standalone background picture), `data-box` (native vector container supporting RGBA fills and CSS `linear-gradient(...)` scrims), `img[data-img]` (independent cropped picture), `data-chart` (JSON spec for native PowerPoint charts), `data-table` (native table), and `data-text` (native textboxes).
2. **Playwright DOM Extraction + PptxGenJS + Native OOXML Gradients**:
   ```bash
   /opt/analytics-venv/bin/python /usr/local/share/agno-sandbox/pptx/extract_and_build.py \
     /sandbox/data/deck.html /sandbox/outputs/deck.pptx \
     --render-dir /sandbox/outputs/preview
   ```
   Playwright Chromium extracts exact paint-order bounding boxes, Pillow crops each image independently, Node.js `compile_pptx.mjs` (`PptxGenJS`) builds native textboxes (`wrap: true` with CJK right-edge buffers), shapes, pictures, charts, and tables, and an OOXML pass upgrades CSS `linear-gradient(...)` boxes to true DrawingML `<a:gradFill>` with `<a:alpha>` stops.
3. **LibreOffice Visual QA & Programmatic Inspection**: With `--render-dir`, LibreOffice Impress + `pdftoppm` renders per-slide PNG previews and prints an editability JSON summary. On the host, `inspect_pptx_editability(path)` verifies textboxes, vector shapes, gradients, pictures, native charts, and flags flattened image decks (`is_flattened_image_deck`).

---

## 5. Zero-Plaintext Credential Providers & Dynamic Egress (HITL)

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
