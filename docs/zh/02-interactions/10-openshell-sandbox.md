# 10. 隔离 Python 沙箱（OpenShell）

`agno_harness.sandbox` 为 Agent 提供基于 [OpenShell](https://github.com/NVIDIA/OpenShell) 的会话级隔离 Python 数据分析沙箱，将重型数据处理（DuckDB、PyArrow、Pandas、Matplotlib、OpenPyXL）与宿主进程完全解耦，并强制执行严格的文件系统与网络边界。

安装可选依赖：

```bash
uv add "agno-harness[sandbox]"
```

`import agno_harness` 不会提前加载 `openshell`；仅在 `OpenShellBackend` 实际连接网关时按需导入。

---

## 1. 两种模式：`compute-only` 与 `scoped-egress`

### `compute-only`（默认，fail-closed）

彻底禁止任何出站网络访问。宿主业务代码通过 `stage_file(...)` 将文件投递到 `/sandbox/data/`，Agent 在离线环境中完成分析并将成果写入 `/sandbox/outputs/`，再经由 `export_artifact(...)` 导出回宿主产物目录。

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

# 宿主侧投递待分析文件（不会作为 LLM 工具暴露）：
await sandbox_toolkit.stage_file("uploads/sales_q1.csv", user_id="u1", thread_id="t1")
```

所有模式与策略字段均使用 Python 3.11+ `StrEnum`（`SandboxMode`、`DynamicEgressPolicy`、`EndpointAccess`、`EndpointEnforcement`、`WorkspaceSyncMode`），同时 100% 向下兼容纯字符串输入与 JSON 序列化。

在 `compute-only` 模式下，`SandboxConfig` 会在构造阶段直接拒绝非空的 `providers`、`allowed_endpoints` 或非 `DynamicEgressPolicy.OFF` 的 `allow_dynamic_egress`。

### `scoped-egress`

仅对显式声明的白名单端点（及可选凭证 Provider）放行受控 HTTPS 出站，并支持按需开启人工确认的动态只读外网域名：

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

### 宿主工作区增量自动同步与大脚本文本透明上传

当 `OpenShellSandboxToolkit` 与 `WorkspaceToolkit` 或其他宿主侧 Agno 工具配合使用时，可显式开启 `host_workspace_dir` + `workspace_sync` 增量同步：

```python
from agno_harness import OpenShellSandboxToolkit, WorkspaceSyncMode

sandbox_toolkit = OpenShellSandboxToolkit(
    sessions,
    host_workspace_dir="workspaces/{user_id}/{thread_id}",
    workspace_sync=WorkspaceSyncMode.READ_WRITE,  # OFF | READ_ONLY | READ_WRITE
)
```

- **Fail-closed 校验**：开启 `workspace_sync` 但未提供 `host_workspace_dir` 时会直接抛出 `ValueError`。
- **极简 LLM 工具面**：`OpenShellSandboxToolkit` 仅注册 `run_python_in_sandbox` 与 `export_artifact`（以及仅在 `SCOPED_EGRESS` 且开启动态出站时注册的 `request_egress_domain`）。模型直接在 `run_python_in_sandbox` 中通过 `Path.rglob`、`ls`/`head`/`wc -l` 或 `duckdb`/`pandas` 预览一次往返检查 `/sandbox/workspace`、`/sandbox/data` 与 `/sandbox/outputs`，宿主目录读取仍由 `WorkspaceToolkit` 负责。
- **增量 Sync-IN（`READ_ONLY` / `READ_WRITE`）**：在每次 `run_python_in_sandbox` 之前，仅将新增或变更的文件（含多级子目录）增量上传到 `/sandbox/workspace/`，并在 `run_python_in_sandbox` 返回 JSON 中附上 `synced_workspace_files`（最多 20 条）；自动排除密钥文件（`.env*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`id_rsa*`、`id_dsa*`、`id_ecdsa*`、`id_ed25519*`、`credentials`、`credentials.json`、`.npmrc`、`.pypirc`、`.netrc`、`.pgpass`、`.envrc`、`*.tfvars`、`*.tfstate*`，放行 `.env.example`/`.env.sample`）、凭证/版本控制/缓存目录（`.ssh`、`.aws`、`.gnupg`、`.kube`、`.git`、`.venv`、`node_modules`、`__pycache__`）、所有文件与目录软链接及超限大文件；沙箱重建时自动失效快照并重新全量同步。
- **显式开启 `.env` 同步与 Key 白名单（`workspace_allow_dotenv=True`、`workspace_dotenv_allowed_keys`）**：默认 `False`（fail-closed），启用时会输出安全告警日志。如业务场景确需向沙箱提供部分 `.env` 变量，建议同时配置 `workspace_dotenv_allowed_keys`（可在 `SandboxConfig` 或 `OpenShellSandboxToolkit` 上配置，后者优先）。配置白名单后，宿主侧会先解析 `.env` / `.env.*` 并仅合成包含白名单 Key 的干净文件再上传，非白名单密钥绝不进入沙箱。强烈建议配合最小权限只读 Key 与 `SandboxMode.SCOPED_EGRESS` 白名单端点使用：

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
    # 可选：在 Toolkit 侧覆盖 config.workspace_dotenv_allowed_keys
    workspace_dotenv_allowed_keys=("ANALYTICS_READONLY_TOKEN",),
)
```

- **增量 Sync-OUT（仅 `READ_WRITE`）与输出脱敏防线**：每次 `run_python_in_sandbox` 结束后，自动将 `/sandbox/outputs/` 中新增或变更的文件（含多级子目录，受 `workspace_max_file_bytes` / `workspace_max_total_bytes` 限制且跳过软链接）同步回 `{host_workspace_dir}/outputs/`（且 Sync-IN 会跳过 `outputs/` 防止回环）。`export_artifact` 与 Sync-OUT 均会拦截凭证类路径与文件名（`.env*`、私钥、`.ssh/`、`.aws/`、`.gnupg/`、`.kube/`、`*.tfvars`、`*.tfstate*` 等）并拒绝沙箱内软链接。默认开启 `redact_output=True` 时，下载会先落盘到私有 `0o600` 临时文件并经 `SecretRedactor` 脱敏后再原子替换到目标路径，扫描所有不超过 5 MiB 的非二进制 UTF-8 产物（仅快速跳过图片/PDF/Office/压缩包/Parquet/DuckDB 等二进制容器格式），同时对 `stdout`、`stderr`、`recovery_hint` 及错误消息脱敏（支持传入 `redact_secrets=[...]`，按沙箱隔离采集已同步 `.env*` 中的非平凡密钥值并保留至沙箱重建，覆盖 Base64 与大小写 URL 编码变体）。由于二进制、非 UTF-8 或超过 5 MiB 的产物无法安全执行文本脱敏，输出脱敏仅作为纵深防御，核心密钥隔离仍应优先使用 OpenShell Gateway 零明文 Provider。
- **大脚本（> 24 KiB）透明执行**：`OpenShellBackend.exec_python` 检测到脚本大于 24 KiB 时，会自动上传到 `/tmp` 临时脚本并通过 `runpy.run_path` 执行并在 `finally` 清理，无感绕过 OpenShell gRPC 的 32 KiB 单参数限制，小脚本仍走直连 `-c` 零开销。

- 在应用启动阶段调用 `sessions.start_reaper(interval_seconds=60.0)`、退出时 `await sessions.stop_reaper()`，可自动停止空闲沙箱并在后续对话唤醒时保留 `/sandbox/data` 与 `/sandbox/outputs`。
- 在 `AgentRuntime` 上注册 `SandboxBridgeModule()` 后，长耗时执行会通过 AG-UI 实时推送 `sandbox.exec.started`、`sandbox.exec.heartbeat`、`sandbox.exec.finished`、`sandbox.artifact.exported` 与 `sandbox.egress.updated` 自定义事件。

---

## 2. Ubuntu 部署与代理 Drop-In 配置

在运行 Docker 与 OpenShell CLI / Gateway 的 Ubuntu 宿主机上，可通过预检接口确认环境就绪：

```python
report = await backend.preflight_check(config)
assert report.ok, report.errors
```

若宿主机位于企业或本地 HTTP 代理之后，可为 OpenShell Gateway（或 Docker 服务）添加 systemd drop-in 配置：

```ini
# /etc/systemd/system/openshell-gateway.service.d/http-proxy.conf
[Service]
Environment="HTTP_PROXY=http://127.0.0.1:7890"
Environment="HTTPS_PROXY=http://127.0.0.1:7890"
Environment="NO_PROXY=localhost,127.0.0.1,::1,.local,.internal"
```

保存后重载并重启服务：

```bash
sudo systemctl daemon-reload
sudo systemctl restart openshell-gateway
```

---

## 3. 官方三档沙箱镜像与自定义扩展

三档官方镜像由统一的多目标 [`resources/templates/sandbox/Dockerfile`](../../../resources/templates/sandbox/Dockerfile) 构建（运行阶段均不含 `pip` 或 `uv`）：

| 档位 | 镜像标签 | 预估体积 | 预设配置 | 内置能力 |
|---|---|---|---|---|
| `slim` | `ghcr.io/brikerman/agno-harness-sandbox:slim` | ~195 MB | `SandboxConfig.slim_preset()` | Python 3.12、`httpx`、`requests`、`beautifulsoup4`、`lxml`、`openpyxl`、`pydantic`、`pyyaml`、`orjson` |
| `analytics` | `ghcr.io/brikerman/agno-harness-sandbox:latest` | ~870 MB | `SandboxConfig()` | `slim` + `duckdb`、`pyarrow`、`pandas`、`numpy`、`matplotlib`、`pillow`、`scipy`、`fonts-wqy-zenhei`、`MPLBACKEND=Agg` |
| `office` | `ghcr.io/brikerman/agno-harness-sandbox:office` | ~2.5 GB | `SandboxConfig.office_preset()` | `analytics` + Node.js 22（`NODE_PATH=/usr/local/lib/node_modules`，内置 `pptxgenjs`、`sharp`）、`python-pptx`、Playwright Chromium（`/usr/local/share/pw-browsers`）、LibreOffice Impress、`poppler-utils`、`fonts-noto-cjk`、`markitdown`、`pdfplumber` |

```python
from agno_harness import SandboxConfig

slim_cfg = SandboxConfig.slim_preset()
analytics_cfg = SandboxConfig()  # 默认 :latest
office_cfg = SandboxConfig.office_preset()  # cpu="4", memory="4Gi", /var 只读, /usr/bin/node
```

### 基于官方镜像使用 `uv` 追加依赖

出于 fail-closed 供应链隔离考虑，官方运行镜像均不包含 `uv` 与 `pip`，且 `/opt/analytics-venv` 在 Landlock 下处于只读保护，避免沙箱代码在运行期修改自身环境。

如需在 `:slim`、`:latest` 或 `:office` 基础上追加业务 Python 依赖且不在最终镜像中残留 `uv`，可在 `docker build` 阶段通过 BuildKit `--mount` 临时挂载 `uv` 二进制：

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

如构建环境位于国内或私有 PyPI 镜像之后，可在 `uv pip install` 中追加 `--default-index https://your-mirror/simple`。随后在 `SandboxConfig` 中指定自定义镜像，并将新增包名加入 `preinstalled_packages`，让模型在系统提示中知晓可用依赖：

```python
from agno_harness import DEFAULT_PREINSTALLED_PACKAGES, SandboxConfig

config = SandboxConfig(
    image="your-registry/custom-sandbox:v1",
    preinstalled_packages=[*DEFAULT_PREINSTALLED_PACKAGES, "scikit-learn", "jieba"],
)
```

---

## 4. 零明文凭证 Provider 与 HITL 动态只读出站

### 零明文凭证注入

不要将 API Key 或密钥放进沙箱环境变量或代码 Prompt。请在 OpenShell Gateway 上创建具名 Provider，由代理层在匹配的白名单端点请求上自动注入鉴权头。

若目标 API 使用 HTTP Basic Auth，可在宿主侧预先编码并配置 `Authorization` 请求头：

```bash
BASIC_TOKEN=$(printf '%s:%s' "$API_KEY" "$API_SECRET" | base64 -w 0)

openshell provider create analytics-api \
  --type generic \
  --header "Authorization: Basic ${BASIC_TOKEN}"
```

在 `SandboxConfig(mode="scoped-egress", providers=["analytics-api"], ...)` 中挂载后，沙箱内 Python 代码无需接触任何明文凭证即可完成请求。

> **注意：** 不要在 `allowed_endpoints` 中重复声明已挂载 OpenShell Provider 自带的 `host:port`。OpenShell 会自动将已挂载 Provider 的端点组合为 `_provider_<name>`，若在 `allowed_endpoints` 中再次配置相同的 `host:port`，会触发策略校验失败（endpoint overlap / 元数据冲突）。`allowed_endpoints` 仅用于配置非 Provider 的额外白名单域名。

### 动态只读出站与 HITL 审批

当 `mode="scoped-egress"` 且 `allow_dynamic_egress="hitl"` 时：

1. `OpenShellSandboxToolkit` 会注册 `request_egress_domain(host, reason)` 并通过 `requires_confirmation_tools=["request_egress_domain"]` 启用 Agno HITL 确认。
2. 模型调用该工具时，Agno 自动暂停运行（`RunPaused`），等待用户在界面中批准或拒绝。
3. 审批通过后（或在 `"auto"` 模式下），`EgressGuard` 会先执行域名语法与 DNS 解析校验，再调用 `openshell policy update --add-endpoint <host>:443:read-only:rest:enforce --wait`。纯 IP、通配符、`localhost`、内网后缀（`.local`、`.internal`、`.lan`、`.home`、`.corp`、`.arpa`）、RFC1918 私网、回环地址、链路本地地址（`169.254.169.254`）及 CGNAT（`100.64.0.0/10`）均会被严格拦截。
4. 策略更新在线生效，不会重启沙箱，也不会丢失 `/sandbox/data` 中已持久化的数据。
