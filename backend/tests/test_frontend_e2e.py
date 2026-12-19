"""
Frontend Build, WebSocket Runtime, Playwright UI E2E & Deployment Smoke Suite.

Runs the REAL compiled frontend (`frontend/dist`) inside headless Chromium
against the REAL FastAPI + Uvicorn + WebSocket + MissionOrchestrator backend
(`backend.app.main:app`) and a controlled local HTTP fixture server.

Zero mocks of WebSocket transport or frontend state; zero live Gemini/external calls.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import re
import socket
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from playwright.sync_api import sync_playwright

from app import main as main_mod
from app import orchestrator as orch_mod
from app.adapters.github_adapter import GitHubAPIAdapter
from app.api.websocket import manager as ws_manager
from app.config import settings
from app.database import db as db_mod
from app.demo_site.server import demo_router
from app.models.actions import ActionPlan, ActionStep


REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"
DEFAULT_DIST_DIR = FRONTEND_DIR / "dist"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class _QuietSPAHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        rel = self.path.split("?", 1)[0].lstrip("/")
        candidate = Path(self.directory) / rel
        if rel and candidate.exists() and candidate.is_file():
            super().do_GET()
            return
        self.path = "/index.html"
        super().do_GET()


def _build_fixture_http_app() -> FastAPI:
    app = FastAPI(title="VECTOR Frontend E2E Local Fixture")
    app.include_router(demo_router)

    state = {"flaky_hits": 0, "always_503_hits": 0}

    @app.post("/fixture/reset")
    async def reset_fixture():
        state["flaky_hits"] = 0
        state["always_503_hits"] = 0
        return {"reset": True}

    @app.get("/repos/octocat/flaky-ok")
    async def flaky_repo():
        state["flaky_hits"] += 1
        if state["flaky_hits"] == 1:
            return JSONResponse(
                {"message": "Service temporarily unavailable"},
                status_code=503,
                headers={"Retry-After": "0"},
            )
        return JSONResponse(
            {
                "id": 4242,
                "full_name": "octocat/flaky-ok",
                "description": "Recovered repository metadata after transient 503",
                "stargazers_count": 777,
                "forks_count": 88,
                "open_issues_count": 3,
                "language": "Python",
                "default_branch": "main",
                "html_url": "https://github.com/octocat/flaky-ok",
            }
        )

    @app.get("/repos/octocat/always-503")
    async def always_503_repo():
        state["always_503_hits"] += 1
        if state["always_503_hits"] >= 2:
            await asyncio.sleep(0.6)
        return JSONResponse(
            {"message": "Upstream service overloaded"},
            status_code=503,
            headers={"Retry-After": "0"},
        )

    @app.get("/fixture/slow-step", response_class=HTMLResponse)
    async def slow_step_page():
        await asyncio.sleep(2.5)
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <h1>Slow Step Complete</h1>
            <div id="slow-complete">SLOW_OK</div>
            </body></html>"""
        )

    return app


@pytest.fixture(scope="module")
def e2e_stack(tmp_path_factory):
    if not (DEFAULT_DIST_DIR / "index.html").exists():
        pytest.skip("frontend/dist not built; run `npm run build` in frontend/ first.")

    tmp_root = tmp_path_factory.mktemp("vector_fe_e2e")
    test_db = tmp_root / "fe_e2e_vector.db"
    artifacts_dir = tmp_root / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    orig_db_file = db_mod.DB_FILE
    orig_wal = db_mod._wal_initialized
    orig_port = settings.PORT
    orig_headless = settings.BROWSER_HEADLESS
    orig_artifacts = settings.ARTIFACTS_DIR
    orig_planner = settings.PLANNER_MODE
    orig_key = settings.GEMINI_API_KEY
    orig_domains = settings.ALLOWED_DOMAINS
    orig_gh_url = GitHubAPIAdapter.BASE_URL
    orig_create_plan = orch_mod.MockPlanner.create_plan
    orig_connect_mission = ws_manager.connect_mission
    backend_loop_holder: Dict[str, Any] = {"loop": None}

    # Start controlled local fixture HTTP server (mock GitHub + slow/flaky endpoints + /demo)
    fixture_port = _find_free_port()
    fixture_app = _build_fixture_http_app()
    fixture_server = uvicorn.Server(
        uvicorn.Config(fixture_app, host="127.0.0.1", port=fixture_port, log_level="warning")
    )
    fixture_thread = threading.Thread(target=fixture_server.run, daemon=True)
    fixture_thread.start()
    fixture_url = f"http://127.0.0.1:{fixture_port}"

    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx.get(f"{fixture_url}/demo/", timeout=1.0).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    # Choose backend port: reuse 8000 so default frontend/dist works directly if free;
    # otherwise build a temp bundle pointing to an ephemeral backend port.
    dist_dir = DEFAULT_DIST_DIR
    if _is_port_free(8000):
        backend_port = 8000
    else:
        backend_port = _find_free_port()
        dist_dir = tmp_root / "dist"
        env = os.environ.copy()
        env["VITE_API_URL"] = f"http://127.0.0.1:{backend_port}/api"
        env["VITE_WS_URL"] = f"ws://127.0.0.1:{backend_port}"
        npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
        subprocess.run(
            [npm_cmd, "run", "build", "--", "--outDir", str(dist_dir)],
            cwd=str(FRONTEND_DIR),
            env=env,
            check=True,
        )

    # Isolate database and settings before launching real backend.app.main:app
    db_mod.DB_FILE = test_db
    db_mod._wal_initialized = False
    db_mod.init_db()
    settings.PORT = backend_port
    settings.BROWSER_HEADLESS = True
    settings.ARTIFACTS_DIR = str(artifacts_dir)
    settings.PLANNER_MODE = "deterministic"
    settings.GEMINI_API_KEY = ""
    settings.ALLOWED_DOMAINS = "127.0.0.1,localhost,api.github.com"
    GitHubAPIAdapter.BASE_URL = fixture_url

    async def _capturing_connect_mission(websocket, mission_id: str):
        backend_loop_holder["loop"] = asyncio.get_running_loop()
        return await orig_connect_mission(websocket, mission_id)

    ws_manager.connect_mission = _capturing_connect_mission

    # Deterministic planner scenarios keyed by task keyword
    async def scenario_plan(self_planner, task: str, *args, **kwargs):
        t = (task or "").lower()
        if "e2e_api_retry_success" in t:
            return ActionPlan(
                task=task,
                reasoning="Run step-level GitHub API operation against transient 503->200 endpoint.",
                allowed_domains=["127.0.0.1", "api.github.com"],
                steps=[
                    ActionStep(
                        step_id="step_api_recover",
                        action_type="api_operation",
                        intent="Fetch octocat/flaky-ok repository metadata via API",
                        input_value="Search GitHub octocat/flaky-ok repo",
                        verification_method="api_status",
                        retry_policy=2,
                    )
                ],
            )
        if "e2e_api_exhausted" in t:
            return ActionPlan(
                task=task,
                reasoning="Exercise bounded retry exhaustion against persistent HTTP 503 endpoint.",
                allowed_domains=["127.0.0.1", "api.github.com"],
                steps=[
                    ActionStep(
                        step_id="step_api_exhaust",
                        action_type="api_operation",
                        intent="Fetch octocat/always-503 repository metadata via API",
                        input_value="Search GitHub octocat/always-503 repo",
                        verification_method="api_status",
                        retry_policy=1,
                    )
                ],
            )
        if "e2e_clarify_input" in t:
            return ActionPlan(
                task=task,
                reasoning="Trigger clarification flow requesting local media folder selection.",
                allowed_domains=["127.0.0.1"],
                steps=[
                    ActionStep(
                        step_id="step_clarify",
                        action_type="request_clarification",
                        intent="Request local Downloads folder selection from user",
                        metadata={"action_required": "local_media_picker", "requested_folder": "Downloads"},
                    )
                ],
            )
        if "e2e_reconnect_artifact" in t:
            return ActionPlan(
                task=task,
                reasoning="Navigate, download invoice artifact, then open slow page so WS reconnect can run mid-flight.",
                allowed_domains=["127.0.0.1"],
                steps=[
                    ActionStep(
                        step_id="step_nav_demo",
                        action_type="navigate",
                        intent="Navigate to invoice detail page",
                        input_value=f"{fixture_url}/demo/invoices/INV-2026-004",
                        verification_method="element_present",
                        verification_target="#btn-download-detail",
                    ),
                    ActionStep(
                        step_id="step_dl_invoice",
                        action_type="download_file",
                        intent="Download invoice CSV artifact",
                        target_locator_value="#btn-download-detail",
                        verification_method="file_downloaded",
                    ),
                    ActionStep(
                        step_id="step_slow_page",
                        action_type="navigate",
                        intent="Navigate to slow verification page",
                        input_value=f"{fixture_url}/fixture/slow-step",
                        verification_method="element_present",
                        verification_target="#slow-complete",
                    ),
                ],
            )
        return await orig_create_plan(self_planner, task, *args, **kwargs)

    orch_mod.MockPlanner.create_plan = scenario_plan

    backend_server = uvicorn.Server(
        uvicorn.Config(main_mod.app, host="127.0.0.1", port=backend_port, log_level="warning")
    )
    backend_thread = threading.Thread(target=backend_server.run, daemon=True)
    backend_thread.start()
    backend_url = f"http://127.0.0.1:{backend_port}"

    deadline = time.time() + 12.0
    ready = False
    while time.time() < deadline:
        try:
            if httpx.get(f"{backend_url}/api/health", timeout=1.0).status_code == 200:
                ready = True
                break
        except Exception:
            time.sleep(0.1)
    if not ready:
        backend_server.should_exit = True
        fixture_server.should_exit = True
        raise RuntimeError("Backend FastAPI server failed to start for frontend E2E tests.")

    # Serve compiled frontend SPA
    fe_port = _find_free_port()
    handler = functools.partial(_QuietSPAHandler, directory=str(dist_dir))
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", fe_port), handler)
    fe_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    fe_thread.start()
    frontend_url = f"http://127.0.0.1:{fe_port}"

    try:
        yield {
            "frontend_url": frontend_url,
            "backend_url": backend_url,
            "fixture_url": fixture_url,
            "dist_dir": dist_dir,
            "backend_loop": backend_loop_holder,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()
        backend_server.should_exit = True
        fixture_server.should_exit = True
        backend_thread.join(timeout=5.0)
        fixture_thread.join(timeout=5.0)

        ws_manager.connect_mission = orig_connect_mission
        orch_mod.MockPlanner.create_plan = orig_create_plan
        GitHubAPIAdapter.BASE_URL = orig_gh_url
        settings.ALLOWED_DOMAINS = orig_domains
        settings.GEMINI_API_KEY = orig_key
        settings.PLANNER_MODE = orig_planner
        settings.ARTIFACTS_DIR = orig_artifacts
        settings.BROWSER_HEADLESS = orig_headless
        settings.PORT = orig_port
        db_mod.DB_FILE = orig_db_file
        db_mod._wal_initialized = orig_wal


def _submit_mission_ui(page, task_text: str) -> None:
    page.get_by_text("BACKEND ONLINE", exact=False).wait_for(state="visible", timeout=15000)
    textarea = page.locator("textarea").first
    textarea.fill(task_text)
    launch_btn = page.get_by_role("button", name=re.compile(r"launch|execute|run mission", re.I)).first
    launch_btn.click()


def _attach_ws_collector(page) -> List[Dict[str, Any]]:
    collected: List[Dict[str, Any]] = []

    def on_ws(ws):
        if "/ws/missions/" in ws.url:
            def on_frame(payload):
                try:
                    data = json.loads(payload)
                    if isinstance(data, dict) and "event_type" in data:
                        collected.append(data)
                except Exception:
                    pass

            ws.on("framereceived", on_frame)

    page.on("websocket", on_ws)
    return collected


def test_frontend_e2e_api_retry_recovery_and_inspector(e2e_stack):
    httpx.post(f"{e2e_stack['fixture_url']}/fixture/reset", timeout=2.0)

    page_errors: List[str] = []
    console_errors: List[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 960})
        page = context.new_page()
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        ws_events = _attach_ws_collector(page)

        page.goto(e2e_stack["frontend_url"], wait_until="networkidle")
        _submit_mission_ui(page, "e2e_api_retry_success")

        # Wait for mission completion & verified audit report
        page.get_by_text("VERIFIED OUTCOME", exact=False).wait_for(state="visible", timeout=25000)

        received_types = [e.get("event_type") for e in ws_events]
        for expected_event in [
            "api_action_started",
            "failure_classified",
            "retry_decision",
            "retry_started",
            "recovery_succeeded",
            "api_action_completed",
            "mission_completed",
        ]:
            assert expected_event in received_types, f"Missing WS event {expected_event} in {received_types}"

        body_text = page.locator("body").inner_text()
        for expected_ui_msg in [
            "Executing API operation:",
            "Classified failure for",
            "Bounded retry permitted",
            "Retrying step",
            "Recovery succeeded for step",
            "API step completed and verified:",
            "Mission finalized with verdict: 'success'",
        ]:
            assert expected_ui_msg in body_text, f"Missing rendered UI message '{expected_ui_msg}'"

        # Inspect the step node to verify ActionInspector details (ADAPTER: API, RETRIES: 1, FAILURE)
        page.get_by_text("step_api_recover", exact=False).first.click()
        inspector_text = page.locator("body").inner_text()
        assert "ADAPTER: API" in inspector_text.upper()
        assert "RETRIES: 1" in inspector_text
        assert "FAILURE:" in inspector_text

        assert page_errors == [], f"Uncaught page errors: {page_errors}"
        assert console_errors == [], f"Browser console errors: {console_errors}"
        browser.close()


def test_frontend_e2e_retry_status_and_recovery_exhaustion(e2e_stack):
    httpx.post(f"{e2e_stack['fixture_url']}/fixture/reset", timeout=2.0)

    page_errors: List[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        ws_events = _attach_ws_collector(page)

        page.goto(e2e_stack["frontend_url"], wait_until="networkidle")
        _submit_mission_ui(page, "e2e_api_exhausted")

        # Observe live RETRYING status visualization before exhaustion completes
        page.get_by_text("RETRYING", exact=True).first.wait_for(state="visible", timeout=15000)

        # Wait for terminal failure & exhaustion message in EventStream
        page.get_by_text("Recovery exhausted for step", exact=False).wait_for(state="visible", timeout=25000)
        page.get_by_text("STATUS: FAILED", exact=False).wait_for(state="visible", timeout=10000)

        received_types = [e.get("event_type") for e in ws_events]
        for expected in [
            "api_action_started",
            "failure_classified",
            "retry_decision",
            "retry_started",
            "recovery_exhausted",
            "api_action_failed",
            "mission_failed",
        ]:
            assert expected in received_types, f"Missing WS event {expected} in {received_types}"

        # Inspect exhausted step
        page.get_by_text("step_api_exhaust", exact=False).first.click()
        inspector_text = page.locator("body").inner_text()
        assert "Execution Error:" in inspector_text
        assert "RETRIES: 1" in inspector_text
        assert "FAILURE:" in inspector_text
        assert page_errors == []
        browser.close()


def test_frontend_e2e_clarification_needs_input(e2e_stack):
    httpx.post(f"{e2e_stack['fixture_url']}/fixture/reset", timeout=2.0)

    page_errors: List[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        ws_events = _attach_ws_collector(page)

        page.goto(e2e_stack["frontend_url"], wait_until="networkidle")
        _submit_mission_ui(page, "e2e_clarify_input")

        page.get_by_text("STATUS: NEEDS_INPUT", exact=False).wait_for(state="visible", timeout=20000)
        page.get_by_text("Downloads", exact=False).first.wait_for(state="visible", timeout=10000)
        assert "needs_input" in [e.get("event_type") for e in ws_events]
        assert page_errors == []
        browser.close()


def test_frontend_e2e_ws_reconnect_replay_no_duplicates_and_mission_isolation(e2e_stack):
    httpx.post(f"{e2e_stack['fixture_url']}/fixture/reset", timeout=2.0)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})

        ws_urls_opened: List[str] = []
        ws_events: List[Dict[str, Any]] = []

        def on_ws(ws):
            if "/ws/missions/" in ws.url:
                ws_urls_opened.append(ws.url)

                def on_frame(payload):
                    try:
                        data = json.loads(payload)
                        if isinstance(data, dict) and "event_type" in data:
                            ws_events.append(data)
                    except Exception:
                        pass

                ws.on("framereceived", on_frame)

        page.on("websocket", on_ws)
        page.goto(e2e_stack["frontend_url"], wait_until="networkidle")

        # Mission A: produces artifact_created, then hits slow-step so we can drop WS abnormally mid-run
        _submit_mission_ui(page, "e2e_reconnect_artifact")

        # Wait until artifact_created message is visible (Mission A is mid-flight in step_slow_page)
        page.get_by_text("Verified artifact generated:", exact=False).wait_for(state="visible", timeout=20000)
        assert len(ws_urls_opened) >= 1
        mission_a_id = ws_urls_opened[-1].rsplit("/", 1)[-1]

        # Force an unclean server-side WebSocket closure (code=1011) so MissionSocketClient auto-reconnects
        closed_ok = False
        conns = list(ws_manager.active_mission_connections.get(mission_a_id, []))
        backend_loop = e2e_stack["backend_loop"].get("loop")
        if conns and backend_loop:
            fut = asyncio.run_coroutine_threadsafe(
                conns[0].close(code=1011, reason="Simulated transient proxy drop"),
                backend_loop,
            )
            fut.result(timeout=5.0)
            closed_ok = True
        assert closed_ok, "Expected active server-side WS connection for Mission A"

        # Wait for MissionSocketClient to reconnect automatically and Mission A to finish
        page.get_by_text("VERIFIED OUTCOME", exact=False).wait_for(state="visible", timeout=25000)
        a_sockets = [u for u in ws_urls_opened if u.endswith(f"/{mission_a_id}")]
        assert len(a_sockets) >= 2, f"Expected WS auto-reconnect for {mission_a_id}, saw: {ws_urls_opened}"

        # Confirm backend replayed events over the second WS connection (raw frame count > unique UI rows)
        replayed_artifact_frames = [
            e for e in ws_events if e.get("mission_id") == mission_a_id and e.get("event_type") == "artifact_created"
        ]
        assert len(replayed_artifact_frames) >= 2, "Expected backend WS replay of artifact_created on reconnect"

        # Assert replay did NOT duplicate UI event rows or artifacts
        assert page.get_by_text("Verified artifact generated:", exact=False).count() == 1
        with page.expect_download() as dl_info:
            page.get_by_role("button", name=re.compile(r"EXPORT DOSSIER", re.I)).click()
        dossier = json.loads(Path(dl_info.value.path()).read_text(encoding="utf-8"))
        assert len(dossier.get("artifacts", [])) == 1, f"Expected deduplicated artifact count 1, got: {dossier.get('artifacts')}"

        # Verify plan_generated did not revert step_nav_demo / step_dl_invoice to pending
        steps_api_m1 = httpx.get(f"{e2e_stack['backend_url']}/api/missions/{mission_a_id}", timeout=5.0).json()["steps"]
        assert all(s["status"] == "completed" for s in steps_api_m1)

        # Now start Mission B in the same SPA session and verify Mission A state is purged with zero stale leakage
        _submit_mission_ui(page, "e2e_api_retry_success")
        page.get_by_text("step_api_recover", exact=False).first.wait_for(state="visible", timeout=25000)
        page.get_by_text("VERIFIED OUTCOME", exact=False).wait_for(state="visible", timeout=25000)

        body_after_m2 = page.locator("body").inner_text()
        assert "step_dl_invoice" not in body_after_m2, "Stale step from Mission A leaked into Mission B"
        assert "Verified artifact generated:" not in body_after_m2, "Stale artifact event from Mission A leaked into Mission B"
        browser.close()


def test_deployment_config_cors_health_and_bundle_secret_scan(e2e_stack):
    backend_url = e2e_stack["backend_url"]

    # 1. Health & Ping endpoints
    health = httpx.get(f"{backend_url}/api/health", timeout=5.0)
    assert health.status_code == 200
    h_json = health.json()
    assert h_json["status"] == "operational"
    assert h_json["database_connected"] is True
    assert "gemini_api_key_configured" in h_json
    assert "GEMINI_API_KEY" not in json.dumps(h_json)

    ping = httpx.get(f"{backend_url}/api/ping", timeout=5.0)
    assert ping.status_code == 200
    assert ping.json()["status"] == "pong"

    # 2. CORS preflight for Vercel production origin
    cors_resp = httpx.options(
        f"{backend_url}/api/missions",
        headers={
            "Origin": "https://vector-chi-inky.vercel.app",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
        timeout=5.0,
    )
    assert cors_resp.status_code in (200, 204)
    assert cors_resp.headers.get("access-control-allow-origin") == "https://vector-chi-inky.vercel.app"

    # 3. Built frontend bundle scan: no secret leaks
    secret_patterns = [
        re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
        re.compile(r"sk-[0-9A-Za-z]{20,}"),
        re.compile(r"ghp_[0-9A-Za-z]{20,}"),
        re.compile(r"GEMINI_API_KEY\s*=\s*['\"][^'\"]+['\"]"),
    ]
    asset_files = list((e2e_stack["dist_dir"] / "assets").glob("*"))
    assert len(asset_files) > 0, "Expected built JS/CSS assets in dist/assets"
    for f in asset_files:
        text = f.read_text(encoding="utf-8", errors="ignore")
        for pat in secret_patterns:
            assert pat.search(text) is None, f"Potential secret pattern {pat.pattern} found in {f.name}"

    # 4. Deployment config verification (render.yaml, vercel.json, Dockerfile)
    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "healthCheckPath: /api/health" in render_yaml
    assert "playwright install chromium" in render_yaml
    assert "uvicorn backend.app.main:app" in render_yaml
    assert 'BROWSER_HEADLESS' in render_yaml

    root_vercel = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    fe_vercel = json.loads((FRONTEND_DIR / "vercel.json").read_text(encoding="utf-8"))
    assert root_vercel["outputDirectory"] == "frontend/dist"
    assert any(r.get("destination") == "/index.html" for r in root_vercel.get("rewrites", []))
    assert any(r.get("destination") == "/index.html" for r in fe_vercel.get("rewrites", []))


def test_frontend_e2e_guardrail_rejection_inspector_accuracy(e2e_stack):
    """Verify UI sends demo_mode=true for procurement and ActionInspector marks failed SSRF/allowlist check with ✗."""
    httpx.post(f"{e2e_stack['fixture_url']}/fixture/reset", timeout=2.0)

    captured_payloads: List[Dict[str, Any]] = []
    orig_create_plan = orch_mod.MockPlanner.create_plan

    async def blocked_domain_plan(self_planner, task: str, *args, **kwargs):
        if "e2e_ssrf_reject" in (task or "").lower():
            return ActionPlan(
                task=task,
                reasoning="Attempt blocked SSRF navigation to verify ActionInspector shows failure icon.",
                allowed_domains=["api.github.com"],
                steps=[
                    ActionStep(
                        step_id="step_blocked_nav",
                        action_type="navigate",
                        intent="Attempt disallowed metadata navigation",
                        input_value="http://169.254.169.254/latest/meta-data/",
                        verification_method="url_match",
                        verification_target="meta-data",
                    )
                ],
            )
        return await orig_create_plan(self_planner, task, *args, **kwargs)

    orch_mod.MockPlanner.create_plan = blocked_domain_plan
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.on(
                "request",
                lambda req: captured_payloads.append(req.post_data_json)
                if req.method == "POST" and req.url.endswith("/api/missions") and req.post_data_json
                else None,
            )

            page.goto(e2e_stack["frontend_url"], wait_until="networkidle")

            # Verify CommandDeck automatically activates demo_mode for synthetic procurement prompt on desktop
            # and completes end-to-end against 127.0.0.1:$PORT/demo/form
            _submit_mission_ui(page, "Fill procurement requisition form and submit")
            page.get_by_text("VERIFIED OUTCOME", exact=False).wait_for(state="visible", timeout=25000)
            assert any(p_item.get("demo_mode") is True for p_item in captured_payloads)

            # Submit guardrail rejection check and verify ActionInspector shows ✗ on Domain & SSRF Safe
            _submit_mission_ui(page, "e2e_ssrf_reject")
            page.get_by_text("GATE REJECTED", exact=True).wait_for(state="visible", timeout=20000)
            page.get_by_text("step_blocked_nav", exact=False).first.click()

            domain_row = page.locator("div.flex.items-center.gap-1", has_text="Domain & SSRF Safe").first
            assert "✗" in domain_row.inner_text(), f"Expected ✗ on rejected Domain & SSRF Safe row, got: {domain_row.inner_text()}"
            browser.close()
    finally:
        orch_mod.MockPlanner.create_plan = orig_create_plan
