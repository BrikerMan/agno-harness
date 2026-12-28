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

# 宿主侧投递待分析文件（不会作为 LLM 工具暴露）：
await sandbox_toolkit.stage_file("uploads/sales_q1.csv", user_id="u1", thread_id="t1")
```

在 `compute-only` 模式下，`SandboxConfig` 会在构造阶段直接拒绝非空的 `providers`、`allowed_endpoints` 或非 `"off"` 的 `allow_dynamic_egress`。

### `scoped-egress`

仅对显式声明的白名单端点（及可选凭证 Provider）放行受控 HTTPS 出站，并支持按需开启人工确认的动态只读外网域名：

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
| `slim` | `ghcr.io/brikerman/agno-harness-sandbox:slim` | ~250 MB | `SandboxConfig.slim_preset()` | Python 3.12、`httpx`、`requests`、`beautifulsoup4`、`lxml`、`openpyxl`、`pydantic`、`pyyaml`、`orjson` |
| `analytics` | `ghcr.io/brikerman/agno-harness-sandbox:latest` | ~1.5 GB | `SandboxConfig()` | `slim` + `duckdb`、`pyarrow`、`pandas`、`numpy`、`matplotlib`、`pillow`、`scipy`、`fonts-wqy-zenhei`、`MPLBACKEND=Agg` |
| `office` | `ghcr.io/brikerman/agno-harness-sandbox:office` | ~4.2 GB | `SandboxConfig.office_preset()` | `analytics` + Node.js 22、`pptxgenjs`、`sharp`、`python-pptx`、Playwright Chromium（`/usr/local/share/pw-browsers`）、LibreOffice Impress、`poppler-utils`、`fonts-noto-cjk`、`markitdown`、`pdfplumber` |

```python
from agno_harness import SandboxConfig

slim_cfg = SandboxConfig.slim_preset()
analytics_cfg = SandboxConfig()  # 默认 :latest
office_cfg = SandboxConfig.office_preset()  # cpu="4", memory="4Gi", /var 只读, /usr/bin/node
```

如需追加业务专属依赖，可基于任意档位镜像进行两阶段扩展：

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

随后在 `SandboxConfig(image="your-registry/analytics-sandbox:1.0")` 中指定新镜像，并将新增包名加入 `preinstalled_packages` 提示给模型。

---

## 4. 逐元素原生可编辑 PPTX 引擎与视觉质检（`:office`）

`:office` 镜像在 `/usr/local/share/agno-sandbox/pptx/` 内置了 100% 逐元素原生可编辑的 PPTX 渲染管线，严禁将整页幻灯片拍扁为一张背景图：

1. **编写 1280×720 HTML/CSS 幻灯片**：Agent 使用 `section.slide` 与语义标记构建页面：`data-bg-img="1"`（独立底层背景图片）、`data-box`（原生矢量容器，支持 RGBA 透明色与 CSS `linear-gradient(...)` 渐变蒙版）、`img[data-img]`（独立裁切前景图片）、`data-chart`（原生可编辑 PowerPoint 图表 JSON）、`data-table`（原生表格）以及 `data-text`（原生文本框）。
2. **Playwright DOM 布局提取 → PptxGenJS → 原生 OOXML 渐变**：
   ```bash
   /opt/analytics-venv/bin/python /usr/local/share/agno-sandbox/pptx/extract_and_build.py \
     /sandbox/data/deck.html /sandbox/outputs/deck.pptx \
     --render-dir /sandbox/outputs/preview
   ```
   Playwright Chromium 按真实绘制顺序提取几何坐标，Pillow 对每张图片按容器比例与圆角独立裁切，Node.js `compile_pptx.mjs`（`PptxGenJS`）逐一生成原生文本框（始终开启 `wrap: true` 并附带 CJK 右侧留白缓冲）、矢量图形、图片、图表与表格，最后由 OOXML 后处理将 CSS `linear-gradient(...)` 容器升级为真正的 DrawingML `<a:gradFill>` + `<a:alpha>` 渐变图形。
3. **LibreOffice 视觉质检与可编辑性审计**：传入 `--render-dir` 后自动调用 LibreOffice Impress 与 `pdftoppm` 渲染逐页 PNG 预览并输出 QA JSON 报告；宿主侧也可使用 `inspect_pptx_editability(path)` 校验文本框、矢量图形、渐变图形、图片与原生图表数量，并检测是否存在整页拍扁图片（`is_flattened_image_deck`）。

---

## 5. 零明文凭证 Provider 与 HITL 动态只读出站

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
