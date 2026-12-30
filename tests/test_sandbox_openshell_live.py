"""Opt-in live end-to-end tests against a real OpenShell gateway.

Skipped by default. Run explicitly with:
    AGNO_HARNESS_OPENSHELL_LIVE=1 uv run pytest tests/test_sandbox_openshell_live.py -v
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
from ag_ui.core import CustomEvent

from agno_harness.runtime.scope import bind_scope
from agno_harness.runtime.sidechannel import SideChannel, bind_channel
from agno_harness.runtime.translator import make_run_scope
from agno_harness.sandbox import (
    EVENT_SANDBOX_ARTIFACT_EXPORTED,
    EVENT_SANDBOX_EGRESS_UPDATED,
    EVENT_SANDBOX_EXEC_FINISHED,
    EVENT_SANDBOX_EXEC_STARTED,
    EndpointRule,
    OpenShellBackend,
    OpenShellSandboxToolkit,
    SandboxBridgeModule,
    SandboxConfig,
    SandboxMode,
    SandboxSessionManager,
    WorkspaceSyncMode,
)

LIVE_ENABLED = os.environ.get("AGNO_HARNESS_OPENSHELL_LIVE") == "1"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not LIVE_ENABLED,
        reason="Set AGNO_HARNESS_OPENSHELL_LIVE=1 to run live OpenShell sandbox integration tests.",
    ),
]


def _base_image() -> str:
    return os.environ.get(
        "AGNO_HARNESS_OPENSHELL_IMAGE",
        "ghcr.io/brikerman/agno-harness-sandbox:latest",
    )


def _unique_thread(prefix: str) -> str:
    return f"live-{prefix}-{uuid.uuid4().hex[:8]}"


async def test_live_1_compute_only_csv_excel_staging_and_cleaning(tmp_path: Path) -> None:
    """Scenario 1: Stage raw CSV/Excel in compute-only mode, clean, and export summary."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(mode="compute-only", image=_base_image(), namespace="live")
    mgr = SandboxSessionManager(cfg, backend)
    toolkit = OpenShellSandboxToolkit(mgr, artifact_root_dir=tmp_path / "artifacts")
    tid = _unique_thread("csv")

    raw_csv = tmp_path / "orders.csv"
    raw_csv.write_text(
        "order_id,amount,ts\n1,100.5,2026-01-01\n2,,not-a-date\n3,250.0,2026-01-03\n",
        encoding="utf-8",
    )
    sb_name = mgr.sandbox_name(user_id="live-u", thread_id=tid)
    try:
        staged = await toolkit.stage_file(raw_csv, user_id="live-u", thread_id=tid)
        assert staged == "/sandbox/data/orders.csv"

        code = """
import json, pandas as pd
df = pd.read_csv('/sandbox/data/orders.csv')
df['ts_clean'] = pd.to_datetime(df['ts'], errors='coerce')
df['amount'] = df['amount'].fillna(0.0)
summary = {'rows': int(len(df)), 'total_amount': float(df['amount'].sum()), 'valid_ts': int(df['ts_clean'].notna().sum())}
with open('/sandbox/outputs/cleaned_summary.json', 'w') as f:
    json.dump(summary, f)
df.to_excel('/sandbox/outputs/cleaned.xlsx', index=False)
print(json.dumps(summary))
"""
        res = await backend.exec_python(
            sb_name,
            code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=60,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, res.stderr
        parsed = json.loads(res.stdout.strip())
        assert parsed == {"rows": 3, "total_amount": 350.5, "valid_ts": 2}

        out_xlsx = tmp_path / "artifacts" / "cleaned.xlsx"
        await backend.download_file(
            sb_name, "/sandbox/outputs/cleaned.xlsx", out_xlsx, workspace=cfg.workspace
        )
        assert out_xlsx.is_file() and out_xlsx.stat().st_size > 0
    finally:
        await mgr.cleanup(sb_name)


async def test_live_2_chinese_matplotlib_png_export(tmp_path: Path) -> None:
    """Scenario 2: Render a CJK Matplotlib chart (MPLBACKEND=Agg + fonts-wqy-zenhei) and export PNG."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(mode="compute-only", image=_base_image(), namespace="live")
    mgr = SandboxSessionManager(cfg, backend)
    tid = _unique_thread("chart")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        code = """
import matplotlib.pyplot as plt
plt.rcParams['font.sans-serif'] = ['WenQuanYi Zen Hei', 'DejaVu Sans']
plt.rcParams['axes.unicode_minus'] = False
fig, ax = plt.subplots(figsize=(6, 4))
ax.bar(['一季度', '二季度', '三季度'], [120, 180, 240])
ax.set_title('季度营收趋势')
fig.savefig('/sandbox/outputs/quarterly_cn.png', dpi=120, bbox_inches='tight')
print('saved')
"""
        res = await backend.exec_python(
            sb_name,
            code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=60,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, res.stderr
        out_png = tmp_path / "quarterly_cn.png"
        await backend.download_file(
            sb_name, "/sandbox/outputs/quarterly_cn.png", out_png, workspace=cfg.workspace
        )
        raw = out_png.read_bytes()
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(raw) > 2000
    finally:
        await mgr.cleanup(sb_name)


async def test_live_3_jsonl_to_parquet_duckdb_and_idle_stop_start_persistence(
    tmp_path: Path,
) -> None:
    """Scenario 3: Large JSONL -> Parquet + DuckDB query, then idle stop/start preserves /sandbox/data."""
    now = 0.0
    backend = OpenShellBackend()
    cfg = SandboxConfig(
        mode="compute-only", image=_base_image(), namespace="live", idle_stop_seconds=10
    )
    mgr = SandboxSessionManager(cfg, backend, clock=lambda: now)
    tid = _unique_thread("duckdb")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        prep_code = """
import json, duckdb, pyarrow as pa, pyarrow.parquet as pq
rows = [{'id': i, 'category': f'cat_{i % 5}', 'value': i * 1.5} for i in range(5000)]
with open('/sandbox/data/events.jsonl', 'w') as f:
    for r in rows:
        f.write(json.dumps(r) + '\\n')
table = pa.Table.from_pylist(rows)
pq.write_table(table, '/sandbox/data/events.parquet')
print(duckdb.sql("SELECT count(*), sum(value) FROM '/sandbox/data/events.parquet'").fetchall()[0])
"""
        res1 = await backend.exec_python(
            sb_name,
            prep_code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=60,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res1.exit_code == 0, res1.stderr

        # Trigger idle stop, then wake up and verify /sandbox/data/events.parquet survived
        now = 25.0
        stopped = await mgr.stop_idle_sandboxes()
        assert sb_name in stopped
        assert await backend.get_state(sb_name, workspace=cfg.workspace) == "stopped"

        woke = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
        assert woke == sb_name
        res2 = await backend.exec_python(
            sb_name,
            "import duckdb; print(duckdb.sql(\"SELECT count(*) FROM '/sandbox/data/events.parquet'\").fetchall()[0][0])",
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=60,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res2.exit_code == 0, res2.stderr
        assert res2.stdout.strip() == "5000"
    finally:
        await mgr.cleanup(sb_name)


async def test_live_4_security_boundary_and_traversal_blocks(tmp_path: Path) -> None:
    """Scenario 4: Outbound network blocked in compute-only, no pip/uv, and export_artifact boundary enforced."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(mode="compute-only", image=_base_image(), namespace="live")
    mgr = SandboxSessionManager(cfg, backend)
    toolkit = OpenShellSandboxToolkit(mgr, artifact_root_dir=tmp_path)
    tid = _unique_thread("sec")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        net_code = """
import shutil, urllib.request
assert shutil.which('pip') is None
assert shutil.which('uv') is None
try:
    urllib.request.urlopen('https://example.com', timeout=5)
    raise SystemExit('UNEXPECTED_NETWORK_ACCESS')
except Exception as exc:
    print('BLOCKED:', type(exc).__name__)
"""
        res = await backend.exec_python(
            sb_name,
            net_code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=30,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, res.stderr
        assert "BLOCKED:" in res.stdout

        err_etc = json.loads(await toolkit.export_artifact("/etc/passwd"))
        assert err_etc["status"] == "error"
        err_data = json.loads(await toolkit.export_artifact("/sandbox/data/secret.csv"))
        assert err_data["status"] == "error"
    finally:
        await mgr.cleanup(sb_name)


async def test_live_5_scoped_egress_provider_and_public_api() -> None:
    """Scenario 5: Scoped-egress allowlisted HTTPS fetch and zero-plaintext provider injection."""
    backend = OpenShellBackend()
    provider = os.environ.get("AGNO_HARNESS_OPENSHELL_TEST_PROVIDER")
    header_env = os.environ.get("AGNO_HARNESS_OPENSHELL_TEST_HEADER_ENV")
    header_name = os.environ.get("AGNO_HARNESS_OPENSHELL_TEST_HEADER_NAME", "X-Live-Test-Token")
    secret_value = os.environ.get("AGNO_HARNESS_OPENSHELL_TEST_SECRET_VALUE")
    target_host = os.environ.get("AGNO_HARNESS_OPENSHELL_TEST_HOST", "httpbin.org")
    default_path = "/headers" if (provider and header_env and secret_value) else "/get"
    target_url = os.environ.get(
        "AGNO_HARNESS_OPENSHELL_TEST_URL", f"https://{target_host}{default_path}"
    )
    # When an OpenShell provider is attached, OpenShell automatically composes
    # the provider's endpoints as ``_provider_<name>``. Duplicating the same
    # host:port in ``allowed_endpoints`` causes an endpoint ambiguity error.
    cfg = SandboxConfig(
        mode="scoped-egress",
        image=_base_image(),
        namespace="live",
        providers=[provider] if provider else [],
        allowed_endpoints=(
            [] if provider else [EndpointRule(host=target_host, port=443, access="read-only")]
        ),
    )
    mgr = SandboxSessionManager(cfg, backend)
    tid = _unique_thread("egress")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        if provider and header_env and secret_value:
            code = f"""
import json, os, httpx
env_val = os.environ[{header_env!r}]
assert env_val.startswith("openshell:resolve:"), f"expected placeholder, got {{env_val!r}}"
r = httpx.get({target_url!r}, headers={{{header_name!r}: env_val}}, timeout=20.0)
print(json.dumps({{"status_code": r.status_code, "env_val": env_val, "body": r.json()}}))
"""
            res = await backend.exec_python(
                sb_name,
                code,
                workspace=cfg.workspace,
                python_bin=cfg.python_bin,
                timeout_seconds=45,
                max_output_bytes=cfg.max_output_bytes,
            )
            assert res.exit_code == 0, res.stderr
            payload = json.loads(res.stdout.strip())
            assert payload["status_code"] == 200
            assert payload["env_val"].startswith("openshell:resolve:")
            assert secret_value not in payload["env_val"]
            echoed_headers = {k.lower(): v for k, v in payload["body"].get("headers", {}).items()}
            assert echoed_headers.get(header_name.lower()) == secret_value
        else:
            code = f"""
import httpx
r = httpx.get({target_url!r}, timeout=20.0)
print(r.status_code)
"""
            res = await backend.exec_python(
                sb_name,
                code,
                workspace=cfg.workspace,
                python_bin=cfg.python_bin,
                timeout_seconds=45,
                max_output_bytes=cfg.max_output_bytes,
            )
            assert res.exit_code == 0, res.stderr
            assert res.stdout.strip().startswith("2")
    finally:
        await mgr.cleanup(sb_name)


async def test_live_6_dynamic_readonly_egress_hot_update_preserves_data() -> None:
    """Scenario 6: Hot-add a public read-only domain without restarting or losing /sandbox/data."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(
        mode="scoped-egress",
        image=_base_image(),
        namespace="live",
        allow_dynamic_egress="auto",
    )
    mgr = SandboxSessionManager(cfg, backend)
    tid = _unique_thread("hotegress")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        await backend.exec_python(
            sb_name,
            "open('/sandbox/data/marker.txt', 'w').write('keep-me')",
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=30,
            max_output_bytes=cfg.max_output_bytes,
        )
        await backend.add_egress_endpoint(
            sb_name,
            "example.com",
            port=443,
            workspace=cfg.workspace,
            binaries=cfg.binaries,
        )
        res = await backend.exec_python(
            sb_name,
            """
import httpx
marker = open('/sandbox/data/marker.txt').read()
r = httpx.get('https://example.com', timeout=20.0)
print(marker, r.status_code)
""",
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=45,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, res.stderr
        assert "keep-me 200" in res.stdout
    finally:
        await mgr.cleanup(sb_name)


async def test_live_7_timeout_truncation_cpu_memory_and_wait_deleted() -> None:
    """Scenario 7: CPU/memory creation path, timeout hint, output truncation, and wait_deleted cleanup."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(
        mode="compute-only",
        image=_base_image(),
        namespace="live",
        cpu="1",
        memory="1Gi",
        exec_timeout_seconds=5,
        max_output_bytes=512,
    )
    mgr = SandboxSessionManager(cfg, backend)
    tid = _unique_thread("limits")
    sb_name = await mgr.ensure_ready(user_id="live-u", thread_id=tid)
    try:
        trunc = await backend.exec_python(
            sb_name,
            "print('X' * 5000)",
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=15,
            max_output_bytes=512,
        )
        assert trunc.exit_code == 0
        assert trunc.truncated is True

        timed = await backend.exec_python(
            sb_name,
            "import time; time.sleep(15)",
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=3,
            max_output_bytes=512,
        )
        assert timed.exit_code == 124
        assert timed.recovery_hint is not None
    finally:
        await mgr.cleanup(sb_name)
        assert await backend.get_state(sb_name, workspace=cfg.workspace) == "missing"


async def test_live_8_toolkit_and_bridge_module_end_to_end(tmp_path: Path) -> None:
    """Scenario 8: Full OpenShellSandboxToolkit + SandboxBridgeModule + SideChannel in RunScope."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(
        mode="scoped-egress",
        image=_base_image(),
        namespace="live",
        allow_dynamic_egress="auto",
    )
    mgr = SandboxSessionManager(cfg, backend)
    artifact_dir = tmp_path / "artifacts"
    toolkit = OpenShellSandboxToolkit(mgr, artifact_root_dir=artifact_dir)
    module = SandboxBridgeModule()

    tid = _unique_thread("toolkit")
    scope = make_run_scope(thread_id=tid, run_id="live-run-8", user_id="live-u")
    channel = SideChannel()
    sb_name = mgr.sandbox_name(user_id="live-u", thread_id=tid)

    raw_csv = tmp_path / "metrics.csv"
    raw_csv.write_text("region,revenue\nnorth,100\nsouth,250\n", encoding="utf-8")

    try:
        with bind_scope(scope), bind_channel(channel):
            staged = await toolkit.stage_file(raw_csv)
            assert staged == "/sandbox/data/metrics.csv"

            exec_res = json.loads(
                await toolkit.run_python_in_sandbox(
                    """
import json, duckdb
rows = duckdb.sql("SELECT sum(revenue) FROM read_csv_auto('/sandbox/data/metrics.csv')").fetchall()
total = int(rows[0][0])
with open('/sandbox/outputs/report.json', 'w') as f:
    json.dump({'total_revenue': total}, f)
print(total)
""",
                    purpose="Aggregate staged metrics and write report",
                )
            )
            assert exec_res["status"] == "success", exec_res
            assert exec_res["stdout"].strip() == "350"

            data_files = await backend.list_files(
                sb_name, cfg.data_dir, workspace=cfg.workspace, python_bin=cfg.python_bin
            )
            out_files = await backend.list_files(
                sb_name, cfg.outputs_dir, workspace=cfg.workspace, python_bin=cfg.python_bin
            )
            assert any(f.path == "/sandbox/data/metrics.csv" for f in data_files)
            assert any(f.path == "/sandbox/outputs/report.json" for f in out_files)

            exported = json.loads(await toolkit.export_artifact("/sandbox/outputs/report.json"))
            assert exported["status"] == "success", exported
            exported_file = artifact_dir / "report.json"
            assert json.loads(exported_file.read_text(encoding="utf-8")) == {"total_revenue": 350}

            egress_res = json.loads(
                await toolkit.request_egress_domain(
                    "example.com", "Verify dynamic read-only egress via toolkit"
                )
            )
            assert egress_res["status"] == "success", egress_res

            fetch_res = json.loads(
                await toolkit.run_python_in_sandbox(
                    "import httpx; print(httpx.get('https://example.com', timeout=20.0).status_code)",
                    purpose="Fetch example.com after dynamic policy update",
                )
            )
            assert fetch_res["status"] == "success", fetch_res
            assert fetch_res["stdout"].strip() == "200"

        side_items = channel.drain_nowait()
        custom_events: list[CustomEvent] = []
        for item in side_items:
            assert module.claims_item(item)
            async for ev in module.stage_item(item, scope, convert=lambda _c, _s: iter(())):
                assert isinstance(ev, CustomEvent)
                custom_events.append(ev)

        names = [ev.name for ev in custom_events]
        assert names.count(EVENT_SANDBOX_EXEC_STARTED) == 2
        assert names.count(EVENT_SANDBOX_EXEC_FINISHED) == 2
        assert EVENT_SANDBOX_ARTIFACT_EXPORTED in names
        assert EVENT_SANDBOX_EGRESS_UPDATED in names
        assert module.data(scope)["counts"]["artifacts_exported"] == 1
        assert module.data(scope)["counts"]["egress_updates"] == 1
    finally:
        await mgr.cleanup(sb_name)


@pytest.mark.skipif(
    not os.environ.get("AGNO_HARNESS_OPENSHELL_OFFICE_IMAGE"),
    reason="Set AGNO_HARNESS_OPENSHELL_OFFICE_IMAGE to run Scenario 9 (:office runtime smoke test).",
)
async def test_live_9_office_runtime_smoke(tmp_path: Path) -> None:
    """Scenario 9: Generic :office compute-only runtime smoke (python-pptx, Playwright, Node+pptxgenjs, LibreOffice)."""
    office_image = os.environ["AGNO_HARNESS_OPENSHELL_OFFICE_IMAGE"]
    backend = OpenShellBackend()
    cfg = SandboxConfig.office_preset(
        mode="compute-only",
        image=office_image,
        namespace="live",
        exec_timeout_seconds=180,
    )
    mgr = SandboxSessionManager(cfg, backend)
    tid = _unique_thread("office")
    sb_name = mgr.sandbox_name(user_id="live-u", thread_id=tid)

    try:
        await mgr.ensure_ready(user_id="live-u", thread_id=tid)

        smoke_code = """
import json, os, subprocess
from pathlib import Path
from pptx import Presentation
from playwright.sync_api import sync_playwright

# 1. python-pptx creates a valid PPTX
prs = Presentation()
slide = prs.slides.add_slide(prs.slide_layouts[0])
slide.shapes.title.text = "Office Runtime Smoke Test"
pptx_path = Path("/sandbox/outputs/smoke.pptx")
prs.save(str(pptx_path))

# 2. Verify Python startup (.pth) populated PLAYWRIGHT_BROWSERS_PATH and NODE_PATH automatically
assert os.environ.get("PLAYWRIGHT_BROWSERS_PATH") == "/usr/local/share/pw-browsers", os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
assert os.environ.get("NODE_PATH") == "/usr/local/lib/node_modules", os.environ.get("NODE_PATH")
with sync_playwright() as pw:
    browser = pw.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--no-zygote",
            "--single-process",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-setuid-sandbox",
        ],
    )
    try:
        page = browser.new_page(viewport={"width": 640, "height": 360})
        page.set_content("<html><body><h1 id='ok'>chromium-ok</h1></body></html>")
        heading = page.locator("#ok").inner_text()
    finally:
        browser.close()

# 3. Node.js wrapper resolves pptxgenjs and sharp even with a stripped environment
node_out = subprocess.run(
    [
        "/usr/bin/node",
        "-e",
        "const PptxGenJS = require('pptxgenjs'); const sharp = require('sharp'); "
        "console.log(JSON.stringify({pptxgen: typeof PptxGenJS, sharp: typeof sharp}));",
    ],
    env={"PATH": "/usr/bin:/bin"},
    check=True,
    capture_output=True,
    text=True,
).stdout.strip()
node_info = json.loads(node_out)

# 4. LibreOffice headless converts PPTX -> PDF cleanly
subprocess.run(
    [
        "soffice",
        "--headless",
        "--norestore",
        "-env:UserInstallation=file:///tmp/lo_qa",
        "--convert-to",
        "pdf",
        "--outdir",
        "/sandbox/outputs",
        str(pptx_path),
    ],
    check=True,
    capture_output=True,
    text=True,
)
pdf_path = Path("/sandbox/outputs/smoke.pdf")
assert pdf_path.is_file() and pdf_path.stat().st_size > 1000

print(json.dumps({
    "pptx_bytes": pptx_path.stat().st_size,
    "pdf_bytes": pdf_path.stat().st_size,
    "chromium_heading": heading,
    "node": node_info,
}))
"""
        res = await backend.exec_python(
            sb_name,
            smoke_code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=180,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
        report = json.loads(res.stdout.strip())
        assert report["pptx_bytes"] > 1000
        assert report["pdf_bytes"] > 1000
        assert report["chromium_heading"] == "chromium-ok"
        assert report["node"]["pptxgen"] == "function"
        assert report["node"]["sharp"] == "function"

        local_pdf = tmp_path / "smoke.pdf"
        await backend.download_file(
            sb_name, "/sandbox/outputs/smoke.pdf", local_pdf, workspace=cfg.workspace
        )
        assert local_pdf.read_bytes().startswith(b"%PDF")
    finally:
        await mgr.cleanup(sb_name)


async def test_live_10_workspace_incremental_sync_and_large_script(tmp_path: Path) -> None:
    """Scenario 10: Nested host workspace incremental sync (IN+OUT) and >35 KiB auto-staged script."""
    backend = OpenShellBackend()
    cfg = SandboxConfig(
        mode=SandboxMode.COMPUTE_ONLY,
        image=_base_image(),
        namespace="live",
    )
    mgr = SandboxSessionManager(cfg, backend)
    ws_dir = tmp_path / "host_ws"
    (ws_dir / "reports" / "2026").mkdir(parents=True)
    (ws_dir / "initial.txt").write_text("alpha", encoding="utf-8")
    (ws_dir / "reports" / "2026" / "q4.csv").write_text("metric,val\nrev,99\n", encoding="utf-8")
    (ws_dir / ".env").write_text("DO_NOT_UPLOAD=1", encoding="utf-8")

    toolkit = OpenShellSandboxToolkit(
        mgr,
        host_workspace_dir=ws_dir,
        workspace_sync=WorkspaceSyncMode.READ_WRITE,
    )
    tid = _unique_thread("wssync")
    scope = make_run_scope(thread_id=tid, run_id="live-run-10", user_id="live-u")
    sb_name = mgr.sandbox_name(user_id="live-u", thread_id=tid)

    try:
        with bind_scope(scope):
            # Step 1: Verify initial + nested files synced and .env excluded
            r1 = json.loads(
                await toolkit.run_python_in_sandbox(
                    "import os; from pathlib import Path; "
                    "print(Path('/sandbox/workspace/initial.txt').read_text().strip(), "
                    "Path('/sandbox/workspace/reports/2026/q4.csv').read_text().splitlines()[-1], "
                    "os.path.exists('/sandbox/workspace/.env'))",
                    purpose="Check initial nested workspace sync and secret exclusion",
                )
            )
            assert r1["status"] == "success", r1
            assert r1["stdout"].strip() == "alpha rev,99 False"
            assert "/sandbox/workspace/reports/2026/q4.csv" in r1["synced_workspace_files"]

            # Step 2: Add a mid-session file on host and execute a >35 KiB Python script
            (ws_dir / "mid_session.txt").write_text("beta-42", encoding="utf-8")
            padding = "# " + ("P" * 36_000) + "\n"
            large_script = (
                padding
                + "from pathlib import Path\n"
                + "val = Path('/sandbox/workspace/mid_session.txt').read_text().strip()\n"
                + "out = Path('/sandbox/outputs/charts/summary.txt')\n"
                + "out.parent.mkdir(parents=True, exist_ok=True)\n"
                + "out.write_text(f'synced:{val}')\n"
                + "print('large-ok', val)\n"
            )
            assert len(large_script.encode("utf-8")) > 35_000

            r2 = json.loads(
                await toolkit.run_python_in_sandbox(
                    large_script,
                    purpose="Read mid-session host file from >35 KiB script and write nested output",
                )
            )
            assert r2["status"] == "success", r2
            assert r2["stdout"].strip() == "large-ok beta-42"
            assert r2["synced_workspace_files"] == ["/sandbox/workspace/mid_session.txt"]

            # Step 3: Verify READ_WRITE sync-OUT populated nested {ws_dir}/outputs/charts/summary.txt
            synced_out = ws_dir / "outputs" / "charts" / "summary.txt"
            assert synced_out.is_file()
            assert synced_out.read_text(encoding="utf-8") == "synced:beta-42"
    finally:
        await mgr.cleanup(sb_name)
