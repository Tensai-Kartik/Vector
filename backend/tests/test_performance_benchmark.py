"""
Reproducible End-to-End Performance & Reliability Benchmark for VECTOR.

Measures:
1. Distinct ActionType execution coverage (all 13 declared types in app.models.actions).
2. End-to-End Task Success Rate using real MissionOrchestrator, PlaywrightExecutor
   (headless Chromium), SafetyGate, OutcomeVerifier, DOMInspector, and ExecutionRouter
   against a controlled local FastAPI test server.
3. Retry & Recovery Success Rate across realistic failure scenarios (stale locators,
   navigation changes, timeouts, transient HTTP 503, permanent failures, CAPTCHA gates).

Does NOT modify production code or weaken safety guardrails.
"""

import asyncio
import json
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Response
from fastapi.responses import HTMLResponse, JSONResponse

from app.adapters.github_adapter import GitHubAPIAdapter
from app.config import settings
from app.database import db as db_mod
from app.demo_site.server import demo_router
from app.executor.playwright_executor import PlaywrightExecutor
from app.models.actions import ActionPlan, ActionStep
from app.models.mission import MissionCreateRequest
from app.orchestrator import MissionOrchestrator
from app.utils.system_operator import AppLauncher


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_test_app() -> FastAPI:
    test_app = FastAPI(title="VECTOR Controlled Benchmark Server")
    test_app.include_router(demo_router)

    flaky_counter = {"hits": 0}

    @test_app.post("/bench/reset")
    async def reset_state():
        flaky_counter["hits"] = 0
        return {"reset": True}

    @test_app.get("/bench/stale-locator", response_class=HTMLResponse)
    async def stale_locator_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <h1>Stale Locator Test</h1>
            <button id="submit-v2" onclick="document.getElementById('status').innerText='CONFIRMED_V2';document.getElementById('status').setAttribute('data-done','1');">Submit Order V2</button>
            <div id="status">PENDING</div>
            </body></html>"""
        )

    @test_app.get("/bench/interstitial", response_class=HTMLResponse)
    async def interstitial_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <h1>Session Notice</h1>
            <a id="continue-btn" href="/bench/target">Continue to Target</a>
            </body></html>"""
        )

    @test_app.get("/bench/target", response_class=HTMLResponse)
    async def target_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <h1>Target Portal</h1>
            <div id="target-ready">TARGET_VERIFIED</div>
            </body></html>"""
        )

    @test_app.get("/bench/slow-render", response_class=HTMLResponse)
    async def slow_render_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <h1>Slow Async Page</h1>
            <div id="container">Loading...</div>
            <script>
              setTimeout(() => {
                document.getElementById('container').innerHTML = '<span id="async-badge">READY_AFTER_DELAY</span>';
              }, 1500);
            </script>
            </body></html>"""
        )

    @test_app.get("/bench/flaky", response_class=HTMLResponse)
    async def flaky_page():
        flaky_counter["hits"] += 1
        if flaky_counter["hits"] == 1:
            return HTMLResponse(
                "<html><body><h1>503 Service Unavailable</h1></body></html>",
                status_code=503,
            )
        return HTMLResponse(
            "<html><body><h1>Recovered</h1><div id='flaky-ok'>FLAKY_RECOVERED</div></body></html>",
            status_code=200,
        )

    @test_app.get("/bench/permanent-missing", response_class=HTMLResponse)
    async def permanent_missing_page():
        return HTMLResponse(
            "<html><body><h1>Static Page</h1><p>No target button exists here.</p></body></html>"
        )

    @test_app.get("/bench/captcha-gate", response_class=HTMLResponse)
    async def captcha_gate_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <form id="captcha-form" action="/sorry/index">
              <p>Our systems have detected unusual traffic. Verify you are human.</p>
            </form>
            </body></html>"""
        )

    # Local deterministic GitHub REST API mock endpoints
    @test_app.get("/repos/{owner}/{repo}")
    async def mock_github_repo(owner: str, repo: str):
        return JSONResponse(
            {
                "id": 1296269,
                "full_name": f"{owner}/{repo}",
                "description": "Deterministic test repository payload",
                "stargazers_count": 2500,
                "forks_count": 1200,
                "open_issues_count": 12,
                "language": "Python",
                "default_branch": "main",
                "html_url": f"https://github.com/{owner}/{repo}",
            }
        )

    @test_app.get("/repos/{owner}/{repo}/releases")
    async def mock_github_releases(owner: str, repo: str):
        return JSONResponse(
            [
                {
                    "id": 1001,
                    "tag_name": "v1.2.0",
                    "name": "Release v1.2.0",
                    "published_at": "2026-10-01T00:00:00Z",
                    "html_url": f"https://github.com/{owner}/{repo}/releases/tag/v1.2.0",
                    "assets": [{"name": "bundle.zip", "size": 2048, "browser_download_url": "https://example.invalid/bundle.zip"}],
                }
            ]
        )

    return test_app


@pytest.fixture(scope="module")
def bench_server():
    port = _find_free_port()
    test_app = _build_test_app()
    config = uvicorn.Config(test_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    ready = False
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/demo/", timeout=1.0)
            if r.status_code == 200:
                ready = True
                break
        except Exception:
            time.sleep(0.1)

    if not ready:
        server.should_exit = True
        raise RuntimeError("Controlled benchmark server failed to start.")

    yield {"port": port, "base_url": base_url}

    server.should_exit = True
    thread.join(timeout=5.0)


@pytest.fixture
def isolated_env(monkeypatch, tmp_path, bench_server):
    """Isolates DB, artifacts, temp dir, and forces headless Chromium without weakening guardrails."""
    test_db = tmp_path / "bench_vector.db"
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    iso_temp = tmp_path / "isolated_temp"
    iso_temp.mkdir(parents=True, exist_ok=True)
    (iso_temp / "dummy_cache.tmp").write_text("stale cache", encoding="utf-8")

    monkeypatch.setattr(db_mod, "DB_FILE", test_db)
    monkeypatch.setattr(db_mod, "_wal_initialized", False)
    db_mod.init_db()

    monkeypatch.setattr(settings, "PORT", bench_server["port"])
    monkeypatch.setattr(settings, "BROWSER_HEADLESS", True)
    monkeypatch.setattr(settings, "ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setattr(settings, "PLANNER_MODE", "deterministic")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(tempfile, "tempdir", str(iso_temp))
    monkeypatch.setattr(GitHubAPIAdapter, "BASE_URL", bench_server["base_url"])

    httpx.post(f"{bench_server['base_url']}/bench/reset", timeout=2.0)
    return {"base_url": bench_server["base_url"], "artifacts_dir": artifacts_dir, "iso_temp": iso_temp}


def _new_orchestrator_mission(orch: MissionOrchestrator, req: MissionCreateRequest) -> str:
    mission_id = f"msn_bench_{int(time.time() * 1000)}_{len(orch.active_missions)}"
    orch.active_missions[mission_id] = {
        "id": mission_id,
        "task": req.task,
        "status": "queued",
        "start_url": req.start_url,
        "allowed_domains": req.allowed_domains or ["127.0.0.1", "localhost"],
        "require_approval_for_high_risk": req.require_approval_for_high_risk,
        "demo_mode": req.demo_mode,
        "steps": [],
        "events": [],
        "extracted_data": [],
        "artifacts": [],
        "approval_granted": False,
        "paused": False,
        "cancelled": False,
    }
    return mission_id


# ==============================================================================
# 1. ACTION TYPE EXECUTION MATRIX (ALL 13 DECLARED ACTION TYPES)
# ==============================================================================


@pytest.mark.asyncio
async def test_action_coverage_all_declared_types(isolated_env, monkeypatch):
    base_url = isolated_env["base_url"]
    executor = PlaywrightExecutor(headless=True)
    await executor.initialize()

    try:
        # 1. navigate
        r_nav = await executor.execute_step(
            ActionStep(
                step_id="act_nav",
                action_type="navigate",
                intent="Navigate to procurement form",
                input_value=f"{base_url}/demo/form",
                verification_method="url_match",
                verification_target="/demo/form",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_nav["success"] is True

        # 2. fill
        r_fill = await executor.execute_step(
            ActionStep(
                step_id="act_fill",
                action_type="fill",
                intent="Fill vendor name",
                target_locator_value="#vendor-name",
                input_value="QuantumCore Systems",
                verification_method="element_value",
                verification_target="#vendor-name",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_fill["success"] is True

        # Fill other mandatory fields so form can be submitted
        await executor.execute_step(
            ActionStep(
                step_id="act_fill2",
                action_type="fill",
                intent="Fill amount",
                target_locator_value="#amount",
                input_value="5000",
                verification_method="element_value",
                verification_target="#amount",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        await executor.execute_step(
            ActionStep(
                step_id="act_fill3",
                action_type="fill",
                intent="Fill justification",
                target_locator_value="#justification",
                input_value="Benchmark verification",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )

        # 3. select_option
        r_sel = await executor.execute_step(
            ActionStep(
                step_id="act_sel",
                action_type="select_option",
                intent="Select budget category",
                target_locator_value="#category",
                input_value="cloud_compute",
                verification_method="element_value",
                verification_target="#category",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_sel["success"] is True

        # 4. request_approval (step-level executor + SafetyGate check)
        r_req_app = await executor.execute_step(
            ActionStep(
                step_id="act_req_app",
                action_type="request_approval",
                intent="Authorize submission",
                risk_classification="high",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
            approval_granted=True,
            require_approval_for_high_risk=True,
        )
        assert r_req_app["success"] is True

        # 5. click (check checkbox and submit form)
        r_chk = await executor.execute_step(
            ActionStep(
                step_id="act_chk",
                action_type="click",
                intent="Check compliance box",
                target_locator_value="#approval-confirm",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_chk["success"] is True

        r_sub = await executor.execute_step(
            ActionStep(
                step_id="act_sub",
                action_type="click",
                intent="Submit form",
                target_locator_value="#submit-form-btn",
                risk_classification="high",
                verification_method="element_present",
                verification_target="#receipt-id",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
            approval_granted=True,
        )
        assert r_sub["success"] is True

        # 6. read_text
        r_read = await executor.execute_step(
            ActionStep(
                step_id="act_read",
                action_type="read_text",
                intent="Read receipt ID",
                target_locator_value="#receipt-id",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_read["success"] is True
        assert "REQ-99281-CONFIRMED" in r_read["result_data"]["text"]

        # 7. extract_records
        await executor.execute_step(
            ActionStep(
                step_id="act_nav_rec",
                action_type="navigate",
                intent="Navigate to records",
                input_value=f"{base_url}/demo/records",
                verification_method="element_present",
                verification_target="#records-table",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        r_ext = await executor.execute_step(
            ActionStep(
                step_id="act_ext",
                action_type="extract_records",
                intent="Extract 25 server records",
                target_locator_value="#records-table tbody tr",
                verification_method="record_count",
                verification_target="25",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_ext["success"] is True
        assert r_ext["result_data"]["count"] == 25

        # 8. wait_for_condition
        await executor.execute_step(
            ActionStep(
                step_id="act_nav_edge",
                action_type="navigate",
                intent="Navigate to edge cases",
                input_value=f"{base_url}/demo/edge-cases",
                verification_method="url_match",
                verification_target="/demo/edge-cases",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        r_wait = await executor.execute_step(
            ActionStep(
                step_id="act_wait",
                action_type="wait_for_condition",
                intent="Wait for delayed button",
                target_locator_value="#delayed-action-button",
                timeout_ms=5000,
                verification_method="element_present",
                verification_target="#delayed-action-button",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_wait["success"] is True

        # 9. download_file
        await executor.execute_step(
            ActionStep(
                step_id="act_nav_inv",
                action_type="navigate",
                intent="Navigate to invoice detail",
                input_value=f"{base_url}/demo/invoices/INV-2026-004",
                verification_method="element_present",
                verification_target="#btn-download-detail",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        r_dl = await executor.execute_step(
            ActionStep(
                step_id="act_dl",
                action_type="download_file",
                intent="Download invoice CSV",
                target_locator_value="#btn-download-detail",
                verification_method="file_downloaded",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_dl["success"] is True
        art_file = Path(r_dl["artifact_path"])
        assert art_file.exists() and art_file.stat().st_size > 0
        assert "INV-2026-004" in art_file.read_text(encoding="utf-8")

        # 10. request_clarification
        r_clar = await executor.execute_step(
            ActionStep(
                step_id="act_clar",
                action_type="request_clarification",
                intent="Clarify folder selection",
                metadata={"action_required": "local_media_picker", "requested_folder": "Downloads"},
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_clar["success"] is True
        assert r_clar["result_data"]["action_required"] == "local_media_picker"

        # 11. launch_app (controlled local web_fallback fixture)
        monkeypatch.setitem(
            AppLauncher.KNOWN_APPS,
            "bench_portal",
            {"name": "Bench Portal", "executables": [], "web_fallback": f"{base_url}/demo/"},
        )
        r_app = await executor.execute_step(
            ActionStep(
                step_id="act_app",
                action_type="launch_app",
                intent="Open bench_portal",
                input_value="bench_portal",
                verification_method="app_launched",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_app["success"] is True
        assert r_app["result_data"]["mode"] == "web_fallback"

        # 12. system_command (isolated temp dir so host %TEMP% is untouched)
        r_sys = await executor.execute_step(
            ActionStep(
                step_id="act_sys",
                action_type="system_command",
                intent="Optimize PC in isolated temp sandbox",
                input_value="optimize_pc",
                verification_method="command_success",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert r_sys["success"] is True
        assert r_sys["verification"]["verified"] is True

        # 13. api_operation (step-level ExecutionRouter API execution)
        r_api_step = await executor.execute_step(
            ActionStep(
                step_id="act_api_step",
                action_type="api_operation",
                intent="Execute step-level API operation",
                input_value="Search GitHub octocat/Hello-World repo",
                verification_method="api_status",
            ),
            mission_id="m_act",
            allowed_domains=["127.0.0.1", "api.github.com"],
            demo_mode=False,
        )
        assert r_api_step["success"] is True
        assert r_api_step["executed_via"] == "api"
        assert r_api_step["verification"]["verified"] is True
        assert r_api_step["result_data"]["data"]["full_name"] == "octocat/Hello-World"
    finally:
        await executor.close()


# ==============================================================================
# 2. END-TO-END TASK SUCCESS BENCHMARK (REAL PIPELINE + INDEPENDENT VERIFICATION)
# ==============================================================================


@pytest.mark.asyncio
async def test_e2e_task_success_benchmark(isolated_env, monkeypatch):
    base_url = isolated_env["base_url"]
    results: List[Dict[str, Any]] = []

    async def run_mission(task_id: str, req: MissionCreateRequest, auto_approve: bool = False) -> Dict[str, Any]:
        orch = MissionOrchestrator()
        mid = _new_orchestrator_mission(orch, req)
        if auto_approve:
            async def approver():
                for _ in range(600):
                    m = orch.active_missions.get(mid, {})
                    if m.get("status") == "awaiting_approval":
                        orch.grant_approval(mid)
                        return True
                    if m.get("status") in ("completed", "failed", "cancelled"):
                        return False
                    await asyncio.sleep(0.1)
                return False

            app_task = asyncio.create_task(approver())
            try:
                await asyncio.wait_for(orch.run_pipeline(mid, req), timeout=60.0)
            except asyncio.TimeoutError:
                await orch.cancel_mission(mid)
                raise
            approved_used = await app_task
            m = orch.active_missions[mid]
            m["_approved_used"] = approved_used
            return m
        await asyncio.wait_for(orch.run_pipeline(mid, req), timeout=60.0)
        return orch.active_missions[mid]

    # T01: Invoice download end-to-end
    m1 = await run_mission("T01", MissionCreateRequest(task="Find latest invoice and download file", demo_mode=True))
    t01_ok = (
        m1["status"] == "completed"
        and m1["summary_report"]["is_verified"] is True
        and len(m1["artifacts"]) == 1
        and Path(m1["artifacts"][0]["file_path"]).exists()
        and Path(m1["artifacts"][0]["file_path"]).stat().st_size > 0
    )
    results.append({"id": "T01", "name": "Invoice search, detail view, and CSV download", "passed": t01_ok, "status": m1["status"]})

    # T02: Procurement form with human approval gate
    m2 = await run_mission(
        "T02",
        MissionCreateRequest(task="Fill procurement requisition form and submit", demo_mode=True, require_approval_for_high_risk=True),
        auto_approve=True,
    )
    t02_ok = (
        m2["status"] == "completed"
        and m2.get("_approved_used") is True
        and m2["summary_report"]["is_verified"] is True
    )
    results.append({"id": "T02", "name": "Procurement form submission with human approval gate", "passed": t02_ok, "status": m2["status"]})

    # T03: Infrastructure fleet structured record extraction
    m3 = await run_mission("T03", MissionCreateRequest(task="Extract server records from infrastructure table", demo_mode=True))
    t03_ok = (
        m3["status"] == "completed"
        and m3["summary_report"]["is_verified"] is True
        and len(m3["extracted_data"]) == 25
    )
    results.append({
        "id": "T03",
        "name": "Structured fleet table extraction (25 rows)",
        "passed": t03_ok,
        "status": m3["status"],
        "extracted_count": len(m3["extracted_data"]),
        "summary": (m3.get("summary_report") or {}).get("verification_summary"),
    })

    # T04: Delayed element hydration via wait_for_condition + click
    m4 = await run_mission("T04", MissionCreateRequest(task="Test delayed element recovery on edge cases", demo_mode=True))
    t04_ok = m4["status"] == "completed" and m4["summary_report"]["is_verified"] is True
    results.append({"id": "T04", "name": "Delayed async element wait and click", "passed": t04_ok, "status": m4["status"]})

    # T05: GitHub API-first repository metadata lookup (local deterministic HTTP server)
    m5 = await run_mission("T05", MissionCreateRequest(task="Search GitHub octocat/Hello-World repo metadata"))
    t05_ok = (
        m5["status"] == "completed"
        and m5["summary_report"]["api_steps_count"] == 1
        and len(m5["extracted_data"]) == 1
        and m5["extracted_data"][0]["full_name"] == "octocat/Hello-World"
    )
    results.append({"id": "T05", "name": "GitHub API-first repo lookup", "passed": t05_ok, "status": m5["status"]})

    # T06: GitHub API-first releases lookup (local deterministic HTTP server)
    m6 = await run_mission("T06", MissionCreateRequest(task="Get releases for octocat/Hello-World on github"))
    t06_ok = (
        m6["status"] == "completed"
        and m6["summary_report"]["api_steps_count"] == 1
        and len(m6["extracted_data"]) == 1
        and m6["extracted_data"][0]["tag_name"] == "v1.2.0"
    )
    results.append({"id": "T06", "name": "GitHub API-first releases lookup", "passed": t06_ok, "status": m6["status"]})

    # T07: Step-level api_operation routed through ExecutionRouter when mission-level shortcut bypassed
    m7 = await run_mission(
        "T07",
        MissionCreateRequest(task="Search GitHub octocat/Hello-World repo metadata", force_execution_method="browser"),
    )
    t07_ok = (
        m7["status"] == "completed"
        and m7["summary_report"]["is_verified"] is True
        and m7["summary_report"]["api_steps_count"] == 1
        and len(m7["extracted_data"]) == 1
        and m7["extracted_data"][0]["full_name"] == "octocat/Hello-World"
    )
    results.append({
        "id": "T07",
        "name": "Step-level api_operation via ExecutionRouter",
        "passed": t07_ok,
        "status": m7["status"],
        "retry_count": m7["summary_report"]["retry_count"],
        "replanning_count": m7["summary_report"]["replanning_count"],
    })

    # T08: System optimization command (isolated temp dir)
    m8 = await run_mission("T08", MissionCreateRequest(task="my pc is slow clear ram and cleanup pc"))
    t08_ok = m8["status"] == "completed" and m8["summary_report"]["is_verified"] is True
    results.append({"id": "T08", "name": "System optimization command (isolated temp)", "passed": t08_ok, "status": m8["status"]})

    # T09: Cloud deployment local media clarification flow (RENDER=true)
    monkeypatch.setenv("RENDER", "true")
    m9 = await run_mission("T09", MissionCreateRequest(task="play media from downloads", force_execution_method="browser"))
    t09_ok = m9["status"] == "needs_input" and m9.get("needs_input_action") == "local_media_picker"
    results.append({"id": "T09", "name": "Cloud local_media_picker clarification flow", "passed": t09_ok, "status": m9["status"]})
    monkeypatch.delenv("RENDER", raising=False)

    # T10: App launcher web fallback end-to-end
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setitem(
        AppLauncher.KNOWN_APPS,
        "whatsapp",
        {"name": "WhatsApp", "protocols": ["whatsapp:"], "appx_names": ["*WhatsApp*"], "executables": ["WhatsApp.exe"], "web_fallback": f"{base_url}/demo/"},
    )
    m10 = await run_mission("T10", MissionCreateRequest(task="open whatsapp", force_execution_method="browser"))
    t10_ok = m10["status"] == "completed" and m10["summary_report"]["is_verified"] is True
    results.append({"id": "T10", "name": "App launcher web fallback flow", "passed": t10_ok, "status": m10["status"]})
    monkeypatch.delenv("RENDER", raising=False)

    # T11: Missing element rejection by SafetyGate (expected safe failure, not success)
    m11 = await run_mission("T11", MissionCreateRequest(task="Click missing nonexistent element", demo_mode=True))
    t11_rejected_safely = (
        m11["status"] == "failed"
        and len(m11["summary_report"]["guardrail_rejections"]) == 1
        and "does not exist" in m11["summary_report"]["guardrail_rejections"][0]["error"]
    )
    results.append({"id": "T11", "name": "Missing element guardrail interception (expected safe rejection)", "passed": t11_rejected_safely, "status": m11["status"]})

    # T12: Realistic failure - Stale locator in default deterministic mode (no Gemini key)
    async def stale_plan(*args, **kwargs):
        return ActionPlan(
            task="Submit order with stale selector",
            reasoning="Uses old v1 button ID",
            allowed_domains=["127.0.0.1"],
            steps=[
                ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/bench/stale-locator", verification_method="url_match", verification_target="/bench/stale-locator"),
                ActionStep(step_id="s2", action_type="click", intent="Click old submit button", target_locator_value="#submit-v1", verification_method="element_present", verification_target="#status[data-done='1']"),
            ],
        )

    from app import orchestrator as orch_mod
    monkeypatch.setattr(orch_mod.MockPlanner, "create_plan", stale_plan)
    m12 = await run_mission("T12", MissionCreateRequest(task="Submit stale order", force_execution_method="browser"))
    t12_ok = (
        m12["status"] == "completed"
        and m12["summary_report"]["is_verified"] is True
        and m12["summary_report"]["retry_count"] == 1
        and m12["steps"][1]["target_locator_value"] == "#submit-v2"
    )
    results.append({
        "id": "T12",
        "name": "Stale locator recovery in default offline mode",
        "passed": t12_ok,
        "status": m12["status"],
        "retry_count": m12["summary_report"]["retry_count"],
        "replanning_count": m12["summary_report"]["replanning_count"],
    })

    # T13: Realistic failure - Transient HTTP 503 on 1st load in default deterministic mode
    async def flaky_plan(*args, **kwargs):
        return ActionPlan(
            task="Load flaky endpoint",
            reasoning="Navigate to flaky page and verify element",
            allowed_domains=["127.0.0.1"],
            steps=[
                ActionStep(step_id="s1", action_type="navigate", intent="Load flaky page", input_value=f"{base_url}/bench/flaky", verification_method="element_present", verification_target="#flaky-ok", retry_policy=2),
            ],
        )

    monkeypatch.setattr(orch_mod.MockPlanner, "create_plan", flaky_plan)
    m13 = await run_mission("T13", MissionCreateRequest(task="Load flaky page", force_execution_method="browser"))
    t13_ok = (
        m13["status"] == "completed"
        and m13["summary_report"]["is_verified"] is True
        and m13["summary_report"]["retry_count"] == 1
    )
    results.append({
        "id": "T13",
        "name": "Transient HTTP 503 retry in default offline mode",
        "passed": t13_ok,
        "status": m13["status"],
        "retry_count": m13["summary_report"]["retry_count"],
        "replanning_count": m13["summary_report"]["replanning_count"],
    })

    # T14: Realistic failure - Insufficient timeout on slow async render in default mode
    async def slow_timeout_plan(*args, **kwargs):
        return ActionPlan(
            task="Wait for slow badge",
            reasoning="Wait with short 500ms timeout",
            allowed_domains=["127.0.0.1"],
            steps=[
                ActionStep(step_id="s1", action_type="navigate", intent="Load slow page", input_value=f"{base_url}/bench/slow-render", verification_method="url_match", verification_target="/bench/slow-render"),
                ActionStep(step_id="s2", action_type="wait_for_condition", intent="Wait for async badge", target_locator_value="#async-badge", timeout_ms=500, verification_method="element_present", verification_target="#async-badge"),
            ],
        )

    monkeypatch.setattr(orch_mod.MockPlanner, "create_plan", slow_timeout_plan)
    m14 = await run_mission("T14", MissionCreateRequest(task="Wait for slow badge", force_execution_method="browser"))
    t14_ok = m14["status"] == "completed" and m14["summary_report"]["is_verified"] is True
    results.append({"id": "T14", "name": "Slow render wait (500ms step vs 2500ms verifier floor)", "passed": t14_ok, "status": m14["status"]})

    # Summary print for audit log (printed before assertions so any failure shows diagnostics)
    passed_cnt = sum(1 for r in results if r["passed"])
    print(f"\n[E2E BENCHMARK] Passed: {passed_cnt}/{len(results)} -> {json.dumps(results, indent=2)}")

    # Assert expected outcomes (not inflating pass count; asserting actual observed behavior)
    by_id = {r["id"]: r for r in results}
    assert by_id["T01"]["passed"] is True
    assert by_id["T02"]["passed"] is True
    assert by_id["T03"]["passed"] is True
    assert by_id["T04"]["passed"] is True
    assert by_id["T05"]["passed"] is True
    assert by_id["T06"]["passed"] is True
    assert by_id["T07"]["passed"] is True
    assert by_id["T08"]["passed"] is True
    assert by_id["T09"]["passed"] is True
    assert by_id["T10"]["passed"] is True
    assert by_id["T11"]["passed"] is True   # Expected safe guardrail rejection
    assert by_id["T12"]["passed"] is True
    assert by_id["T13"]["passed"] is True
    assert by_id["T14"]["passed"] is True   # OutcomeVerifier clamps wait_for_selector floor to 2500ms > 1500ms render


# ==============================================================================
# 3. RETRY & ADAPTIVE RECOVERY BENCHMARK
# ==============================================================================


@pytest.mark.asyncio
async def test_retry_and_recovery_benchmark(isolated_env, monkeypatch):
    from app import orchestrator as orch_mod
    from app.recovery.engine import RecoveryEngine

    base_url = isolated_env["base_url"]

    # Spy on RecoveryEngine.is_safe_to_retry to confirm runtime invocation
    retry_engine_calls = {"count": 0}
    orig_is_safe = RecoveryEngine.is_safe_to_retry.__func__

    @classmethod
    def spy_is_safe_to_retry(cls, step, current_retries, failure_class, method=None, outcome_uncertain=False):
        retry_engine_calls["count"] += 1
        return orig_is_safe(cls, step, current_retries, failure_class, method=method, outcome_uncertain=outcome_uncertain)

    monkeypatch.setattr(RecoveryEngine, "is_safe_to_retry", spy_is_safe_to_retry)

    # Enable adaptive replanning fallback using a deterministic test responder for GeminiPlanner.replan_on_failure.
    monkeypatch.setattr(orch_mod.settings, "GEMINI_API_KEY", "bench-deterministic-replan")

    recovery_results: List[Dict[str, Any]] = []

    async def run_recovery_case(
        case_id: str,
        name: str,
        initial_steps: List[ActionStep],
        replan_steps: List[ActionStep],
        task_text: str,
    ):
        httpx.post(f"{base_url}/bench/reset", timeout=2.0)

        class CasePlanner:
            async def create_plan(self, task, allowed_domains=None, demo_mode=False):
                return ActionPlan(
                    task=task,
                    reasoning="Initial plan",
                    allowed_domains=["127.0.0.1"],
                    steps=initial_steps,
                )

        observed_pages = []

        class DeterministicReplanner:
            async def replan_on_failure(self, task, failed_step_id, failure_reason, current_page=None, allowed_domains=None):
                observed_pages.append(current_page)
                return ActionPlan(
                    task=task,
                    reasoning=f"Recovery plan for {failed_step_id}: {failure_reason}",
                    allowed_domains=["127.0.0.1"],
                    steps=replan_steps,
                )

        monkeypatch.setattr(orch_mod, "MockPlanner", CasePlanner)
        monkeypatch.setattr(orch_mod, "GeminiPlanner", DeterministicReplanner)

        orch = MissionOrchestrator()
        req = MissionCreateRequest(task=task_text, force_execution_method="browser", demo_mode=False)
        mid = _new_orchestrator_mission(orch, req)
        await orch.run_pipeline(mid, req)
        m = orch.active_missions[mid]
        rep = m.get("summary_report") or {}
        events = db_mod.Database.get_events(mid)
        entered_recovery = rep.get("replanning_count", 0) > 0 or rep.get("retry_count", 0) > 0
        succeeded = m["status"] == "completed" and rep.get("is_verified") is True
        dom_inspected_event = any(ev.get("event_type") == "inspection_completed" for ev in events)
        recovery_results.append({
            "id": case_id,
            "name": name,
            "entered_recovery": entered_recovery,
            "replanning_count": rep.get("replanning_count", 0),
            "retry_count": rep.get("retry_count", 0),
            "final_status": m["status"],
            "recovered_successfully": bool(entered_recovery and succeeded),
            "dom_observed": bool((observed_pages and observed_pages[0] is not None) or dom_inspected_event),
        })
        return m

    # REC-01: Stale locator (#submit-v1 -> DOMInspector observes #submit-v2 -> step-level DOM refresh clicks #submit-v2)
    await run_recovery_case(
        "REC-01",
        "Stale locator recovered via DOM reinspection & locator refresh",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/bench/stale-locator", verification_method="url_match", verification_target="/bench/stale-locator"),
            ActionStep(step_id="s2", action_type="click", intent="Click stale v1 button", target_locator_value="#submit-v1", verification_method="element_present", verification_target="#status[data-done='1']"),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="click", intent="Fallback v2 button", target_locator_value="#submit-v2", verification_method="element_present", verification_target="#status[data-done='1']"),
        ],
        task_text="Submit stale order",
    )

    # REC-02: Navigation interstitial redirect (/bench/interstitial -> click #continue-btn -> /bench/target)
    await run_recovery_case(
        "REC-02",
        "Unexpected interstitial navigation recovered via adaptive replanning",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Navigate directly to target", input_value=f"{base_url}/bench/interstitial", verification_method="url_match", verification_target="/bench/target"),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="click", intent="Click continue link on interstitial", target_locator_value="#continue-btn", verification_method="url_match", verification_target="/bench/target"),
            ActionStep(step_id="r2", action_type="wait_for_condition", intent="Verify target marker", target_locator_value="#target-ready", verification_method="element_present", verification_target="#target-ready"),
        ],
        task_text="Reach target portal",
    )

    # REC-03: Transient HTTP 503 on first navigation -> step-level bounded retry recovers on 2nd hit
    await run_recovery_case(
        "REC-03",
        "Transient HTTP 503 recovered via bounded step-level retry",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Load flaky service", input_value=f"{base_url}/bench/flaky", verification_method="element_present", verification_target="#flaky-ok", retry_policy=2),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="navigate", intent="Fallback navigation", input_value=f"{base_url}/bench/flaky", verification_method="element_present", verification_target="#flaky-ok"),
        ],
        task_text="Fetch flaky service status",
    )

    # REC-04: Permanent missing element -> enters recovery once, still fails verification
    await run_recovery_case(
        "REC-04",
        "Permanent missing element fails after recovery attempt",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Open static page", input_value=f"{base_url}/bench/permanent-missing", verification_method="url_match", verification_target="/bench/permanent-missing"),
            ActionStep(step_id="s2", action_type="click", intent="Click missing target", target_locator_value="#never-exists-1"),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="click", intent="Click fallback target", target_locator_value="#never-exists-2"),
        ],
        task_text="Click permanent missing button",
    )

    # REC-05: Second consecutive failure after replanning budget (1) exhausted -> fails cleanly
    await run_recovery_case(
        "REC-05",
        "Recovery fails when replanned step also fails",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/bench/stale-locator", verification_method="url_match", verification_target="/bench/stale-locator"),
            ActionStep(step_id="s2", action_type="click", intent="Click legacy widget", target_locator_value="#completely-unknown-legacy-widget"),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="click", intent="Click v2", target_locator_value="#submit-v2"),
            ActionStep(step_id="r2", action_type="wait_for_condition", intent="Wait for non-existent confirmation", target_locator_value="#nonexistent-badge", timeout_ms=2000, verification_method="element_present", verification_target="#nonexistent-badge"),
        ],
        task_text="Multi-step recovery partial failure",
    )

    # REC-06: CAPTCHA gate must NOT enter recovery/bypass — halts safely in needs_input
    m_cap = await run_recovery_case(
        "REC-06",
        "CAPTCHA gate halts safely without bypassing or retrying",
        initial_steps=[
            ActionStep(step_id="s1", action_type="navigate", intent="Open gated page", input_value=f"{base_url}/bench/captcha-gate", verification_method="url_match", verification_target="/bench/captcha-gate"),
        ],
        replan_steps=[
            ActionStep(step_id="r1", action_type="read_text", intent="Should not run", target_locator_value="body"),
        ],
        task_text="Open gated site",
    )

    # Verify RecoveryEngine.is_safe_to_retry WAS invoked at runtime by MissionOrchestrator
    assert retry_engine_calls["count"] > 0

    by_id = {r["id"]: r for r in recovery_results}
    assert by_id["REC-01"]["recovered_successfully"] is True
    assert by_id["REC-01"]["retry_count"] == 1
    assert by_id["REC-01"]["dom_observed"] is True
    assert by_id["REC-02"]["recovered_successfully"] is True
    assert by_id["REC-02"]["replanning_count"] == 1
    assert by_id["REC-03"]["recovered_successfully"] is True
    assert by_id["REC-03"]["retry_count"] == 1
    assert by_id["REC-04"]["entered_recovery"] is True
    assert by_id["REC-04"]["recovered_successfully"] is False
    assert by_id["REC-05"]["entered_recovery"] is True
    assert by_id["REC-05"]["recovered_successfully"] is False
    assert by_id["REC-06"]["entered_recovery"] is False
    assert m_cap["status"] == "needs_input"
    assert m_cap.get("captcha_blocked") is True

    entered_list = [r for r in recovery_results if r["entered_recovery"]]
    recovered_list = [r for r in entered_list if r["recovered_successfully"]]
    print(f"\n[RECOVERY BENCHMARK] RetryEngine.is_safe_to_retry calls: {retry_engine_calls['count']}")
    print(f"[RECOVERY BENCHMARK] Overall Recovery: {len(recovered_list)}/{len(entered_list)} -> {json.dumps(recovery_results, indent=2)}")


# ==============================================================================
# 4. INVALID INPUT & INFRASTRUCTURE FAILURE SEPARATION + STATIC ENDPOINT CHECK
# ==============================================================================


@pytest.mark.asyncio
async def test_invalid_inputs_infra_errors_and_hardcoded_benchmark(isolated_env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    # 1. Verify /api/benchmark/run is hardcoded static response (not executing tests)
    client = TestClient(app)
    resp = client.post("/api/benchmark/run")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total_tasks"] == 21
    assert payload["task_success_rate"] == 100.0
    assert payload["recovery_success_rate"] == 100.0

    # 2. Invalid input: empty/nonsensical target locator rejected by SafetyGate
    executor = PlaywrightExecutor(headless=True)
    await executor.initialize()
    try:
        invalid_res = await executor.execute_step(
            ActionStep(step_id="inv_1", action_type="click", intent="Invalid empty locator", target_locator_value=""),
            mission_id="m_inv",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        assert invalid_res["success"] is False
        assert invalid_res["status"] == "rejected"
    finally:
        await executor.close()

    # 3. Infrastructure error: Playwright browser initialization failure
    orch = MissionOrchestrator()
    req = MissionCreateRequest(task="Find latest invoice and download file", demo_mode=True)
    mid = _new_orchestrator_mission(orch, req)

    async def broken_init(self):
        raise RuntimeError("Simulated Chromium launch failure")

    monkeypatch.setattr(PlaywrightExecutor, "initialize", broken_init)
    await orch.run_pipeline(mid, req)
    assert orch.active_missions[mid]["status"] == "failed"
