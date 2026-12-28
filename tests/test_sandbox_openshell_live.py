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
    SandboxSessionManager,
    inspect_pptx_editability,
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
                await toolkit.run_python(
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

            listed = json.loads(await toolkit.list_sandbox_files("all"))
            assert listed["status"] == "success"
            assert any(f["path"] == "/sandbox/data/metrics.csv" for f in listed["files"]["data"])
            assert any(
                f["path"] == "/sandbox/outputs/report.json" for f in listed["files"]["outputs"]
            )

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
                await toolkit.run_python(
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
    reason="Set AGNO_HARNESS_OPENSHELL_OFFICE_IMAGE to run Scenario 9 (:office native PPTX live test).",
)
async def test_live_9_office_native_editable_pptx_and_visual_render(tmp_path: Path) -> None:
    """Scenario 9: Real :office compute-only sandbox compiles native-editable PPTX + LibreOffice PNG QA."""
    office_image = os.environ["AGNO_HARNESS_OPENSHELL_OFFICE_IMAGE"]
    backend = OpenShellBackend()
    cfg = SandboxConfig.office_preset(
        mode="compute-only",
        image=office_image,
        namespace="live",
        exec_timeout_seconds=180,
    )
    mgr = SandboxSessionManager(cfg, backend)
    artifact_dir = tmp_path / "artifacts"
    toolkit = OpenShellSandboxToolkit(mgr, artifact_root_dir=artifact_dir)
    tid = _unique_thread("office")
    sb_name = mgr.sandbox_name(user_id="live-u", thread_id=tid)

    # Create sample PNGs on host and stage alongside a rich 2-slide 1280x720 HTML deck
    html_file = tmp_path / "deck.html"
    deck_html = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Quarterly Analytics Deck</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: #0f172a; font-family: "Noto Sans CJK SC", sans-serif; }
  section.slide { position: relative; width: 1280px; height: 720px; overflow: hidden; background: #0f172a; }
  .bg { position: absolute; inset: 0; width: 1280px; height: 720px; object-fit: cover; }
  .scrim { position: absolute; inset: 0; background: linear-gradient(180deg, rgba(15, 23, 42, 0.15) 0%, rgba(15, 23, 42, 0.88) 100%); }
  .pill { position: absolute; top: 56px; left: 64px; width: 240px; height: 38px; border-radius: 19px; background: rgba(14, 165, 233, 0.25); border: 1px solid rgba(56, 189, 248, 0.6); }
  .pill-text { position: absolute; top: 64px; left: 82px; width: 210px; height: 24px; color: #7dd3fc; font-size: 16px; font-weight: 700; }
  .title { position: absolute; top: 120px; left: 64px; width: 920px; height: 80px; color: #f8fafc; font-size: 48px; font-weight: 700; }
  .subtitle { position: absolute; top: 216px; left: 64px; width: 840px; height: 48px; color: #cbd5e1; font-size: 22px; }
  .kpi { position: absolute; top: 470px; width: 350px; height: 170px; border-radius: 16px; background: rgba(30, 41, 59, 0.85); border: 1px solid rgba(148, 163, 184, 0.3); }
  .kpi1 { left: 64px; } .kpi2 { left: 465px; } .kpi3 { left: 866px; }
  .kpi-label { position: absolute; top: 494px; width: 300px; height: 28px; color: #94a3b8; font-size: 16px; }
  .kpi-val { position: absolute; top: 536px; width: 300px; height: 56px; color: #38bdf8; font-size: 40px; font-weight: 700; }
  .card { position: absolute; top: 112px; height: 540px; border-radius: 16px; background: #1e293b; border: 1px solid #334155; }
  .left-card { left: 64px; width: 580px; }
  .right-card { left: 676px; width: 540px; }
  .photo { position: absolute; top: 140px; left: 704px; width: 484px; height: 210px; border-radius: 12px; object-fit: cover; }
  .chart { position: absolute; top: 168px; left: 88px; width: 532px; height: 450px; }
  .tbl { position: absolute; top: 380px; left: 704px; width: 484px; height: 240px; }
</style>
</head>
<body>
  <section class="slide">
    <img class="bg" data-bg-img="1" src="hero.png" />
    <div class="scrim" data-box="1"></div>
    <div class="pill" data-box="1"></div>
    <div class="pill-text" data-text="1">2026 Q1 季度分析报告</div>
    <div class="title" data-text="1">产品增长与留存复盘</div>
    <div class="subtitle" data-text="1">原生可编辑 PowerPoint 引擎端到端验收演示</div>
    <div class="kpi kpi1" data-box="1"></div>
    <div class="kpi-label" style="left:88px" data-text="1">季度总营收</div>
    <div class="kpi-val" style="left:88px" data-text="1">$4.82M</div>
    <div class="kpi kpi2" data-box="1"></div>
    <div class="kpi-label" style="left:489px" data-text="1">活跃留存率</div>
    <div class="kpi-val" style="left:489px" data-text="1">68.4%</div>
    <div class="kpi kpi3" data-box="1"></div>
    <div class="kpi-label" style="left:890px" data-text="1">净推荐值 NPS</div>
    <div class="kpi-val" style="left:890px" data-text="1">+54</div>
  </section>
  <section class="slide">
    <div style="position:absolute;top:40px;left:64px;width:900px;height:48px;color:#f8fafc;font-size:32px;font-weight:700;" data-text="1">分渠道增长趋势与核心指标</div>
    <div class="card left-card" data-box="1"></div>
    <div style="position:absolute;top:128px;left:88px;width:400px;height:28px;color:#e2e8f0;font-size:18px;font-weight:700;" data-text="1">月度新增用户（原生图表）</div>
    <div class="chart" data-chart='{"type":"column","title":"Monthly Active Growth","categories":["Jan","Feb","Mar"],"series":[{"name":"Organic","values":[120,165,210],"color":"#38BDF8"},{"name":"Referral","values":[45,70,98],"color":"#A78BFA"}],"options":{"dark":true,"showValue":true}}'></div>
    <div class="card right-card" data-box="1"></div>
    <img class="photo" data-img="1" src="card_photo.png" />
    <div class="tbl" data-table='{"dark":true,"headers":["渠道","转化率","环比"],"rows":[["Organic","6.8%","+1.2%"],["Referral","9.4%","+2.1%"],["Partner","5.1%","+0.6%"]]}'></div>
    <div style="position:absolute;top:668px;left:64px;width:900px;height:24px;color:#94a3b8;font-size:13px;" data-text="1">所有图形、渐变蒙版、图片、图表与表格均为独立原生 OOXML 对象</div>
  </section>
</body>
</html>
"""
    html_file.write_text(deck_html, encoding="utf-8")

    try:
        await mgr.ensure_ready(user_id="live-u", thread_id=tid)
        await toolkit.stage_file(html_file, dest_name="deck.html", user_id="live-u", thread_id=tid)

        # Generate hero.png and card_photo.png inside /sandbox/data and compile + render QA
        run_code = """
import json, subprocess
from PIL import Image, ImageDraw

hero = Image.new("RGB", (1600, 900), (15, 23, 42))
d1 = ImageDraw.Draw(hero)
d1.ellipse([200, 100, 1400, 800], fill=(14, 116, 144))
hero.save("/sandbox/data/hero.png")

photo = Image.new("RGB", (900, 500), (30, 58, 138))
d2 = ImageDraw.Draw(photo)
d2.rectangle([80, 60, 820, 440], fill=(56, 189, 248))
photo.save("/sandbox/data/card_photo.png")

proc = subprocess.run(
    [
        "/opt/analytics-venv/bin/python",
        "/usr/local/share/agno-sandbox/pptx/extract_and_build.py",
        "/sandbox/data/deck.html",
        "/sandbox/outputs/deck.pptx",
        "--render-dir",
        "/sandbox/outputs/preview",
    ],
    check=True,
    capture_output=True,
    text=True,
)
print(proc.stdout)
"""
        res = await backend.exec_python(
            sb_name,
            run_code,
            workspace=cfg.workspace,
            python_bin=cfg.python_bin,
            timeout_seconds=180,
            max_output_bytes=cfg.max_output_bytes,
        )
        assert res.exit_code == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
        qa = json.loads(res.stdout.strip())
        assert qa["slides"] == 2
        assert qa["is_flattened_image_deck"] is False
        assert qa["pictures"] >= 2
        assert qa["vector_shapes"] >= 3
        assert qa["gradient_shapes"] >= 1
        assert qa["native_charts"] >= 1
        assert qa["native_tables"] >= 1
        assert qa["text_shapes"] >= 10
        assert len(qa["preview_pngs"]) == 2

        local_pptx = artifact_dir / "deck.pptx"
        await backend.download_file(
            sb_name, "/sandbox/outputs/deck.pptx", local_pptx, workspace=cfg.workspace
        )
        report = inspect_pptx_editability(local_pptx)
        assert report.slides == 2
        assert report.is_flattened_image_deck is False
        assert report.pictures >= 2
        assert report.vector_shapes >= 3
        assert report.gradient_shapes >= 1
        assert report.native_charts >= 1
        assert report.native_tables >= 1
        assert report.text_shapes >= 10

        for idx, png_sandbox_path in enumerate(qa["preview_pngs"], start=1):
            local_png = artifact_dir / f"slide-{idx}.png"
            await backend.download_file(
                sb_name, png_sandbox_path, local_png, workspace=cfg.workspace
            )
            raw = local_png.read_bytes()
            assert raw.startswith(b"\x89PNG\r\n\x1a\n")
            assert len(raw) > 2000
    finally:
        await mgr.cleanup(sb_name)
