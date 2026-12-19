"""
Comprehensive regression suite covering Phase 7 requirements:
- Step-level API execution (success, validation, SSRF, redirects, 400, 429 Retry-After, 503, timeouts, exhaustion)
- Step-level recovery (bounded retries, non-idempotent protection, uncertain-outcome recheck, event trace)
- Stale locator & ambiguous selector recovery (SafetyGate uniqueness, DOM reinspection, navigation change, replanning)
"""

import asyncio
import json
import socket
import threading
import time
from typing import Any, Dict, List

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.adapters.router import ExecutionRouter
from app.config import settings
from app.database import db as db_mod
from app.demo_site.server import demo_router
from app.executor.playwright_executor import PlaywrightExecutor
from app.guardrails.safety_gate import SafetyGate
from app.models.actions import ActionPlan, ActionStep
from app.models.mission import MissionCreateRequest
from app.orchestrator import MissionOrchestrator


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_regression_app() -> FastAPI:
    app = FastAPI(title="VECTOR Phase 7 Regression Server")
    app.include_router(demo_router)

    state: Dict[str, int] = {"flaky_503": 0, "rate_429": 0, "post_calls": 0}

    @app.post("/reg/reset")
    async def reg_reset():
        state["flaky_503"] = 0
        state["rate_429"] = 0
        state["post_calls"] = 0
        return {"ok": True}

    @app.get("/reg/api/ok")
    async def reg_api_ok(request: Request, q: str = "default"):
        return JSONResponse({"ok": True, "q": q, "auth_seen": bool(request.headers.get("authorization"))})

    @app.post("/reg/api/create")
    async def reg_api_create(request: Request):
        state["post_calls"] += 1
        body = await request.json()
        return JSONResponse({"created": True, "calls": state["post_calls"], "item": body}, status_code=201)

    @app.get("/reg/api/bad-request")
    async def reg_api_400():
        return JSONResponse({"error": "invalid parameter"}, status_code=400)

    @app.get("/reg/api/rate-limit")
    async def reg_api_429():
        state["rate_429"] += 1
        if state["rate_429"] == 1:
            return JSONResponse({"error": "rate limited"}, status_code=429, headers={"Retry-After": "0.15"})
        return JSONResponse({"ok": True, "attempt": state["rate_429"]}, status_code=200)

    @app.get("/reg/api/flaky-503")
    async def reg_api_503():
        state["flaky_503"] += 1
        if state["flaky_503"] == 1:
            return JSONResponse({"error": "service unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "attempt": state["flaky_503"]}, status_code=200)

    @app.get("/reg/api/always-503")
    async def reg_api_always_503():
        return JSONResponse({"error": "still down"}, status_code=503)

    @app.post("/reg/api/non-idempotent-503")
    async def reg_api_post_503():
        state["post_calls"] += 1
        return JSONResponse({"error": "upstream 503"}, status_code=503)

    @app.get("/reg/api/slow")
    async def reg_api_slow():
        await asyncio.sleep(1.5)
        return JSONResponse({"ok": True})

    @app.get("/reg/api/redirect-ssrf")
    async def reg_api_redirect_ssrf():
        return RedirectResponse(url="http://169.254.169.254/latest/meta-data/", status_code=302)

    @app.get("/reg/stale-page", response_class=HTMLResponse)
    async def reg_stale_page():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <button id="checkout-v2" onclick="document.getElementById('out').innerText='CHECKOUT_OK';document.getElementById('out').setAttribute('data-ok','1');">Checkout Order</button>
            <div id="out">IDLE</div>
            </body></html>"""
        )

    @app.get("/reg/ambiguous-stale", response_class=HTMLResponse)
    async def reg_ambiguous_stale():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <button id="save-primary">Save Draft</button>
            <button id="save-secondary">Save Draft</button>
            </body></html>"""
        )

    @app.get("/reg/nav-page-a", response_class=HTMLResponse)
    async def reg_nav_a():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <a id="go-b" href="/reg/nav-page-b">Go Page B</a>
            <button id="page-a-btn">Page A Action</button>
            </body></html>"""
        )

    @app.get("/reg/nav-page-b", response_class=HTMLResponse)
    async def reg_nav_b():
        return HTMLResponse(
            """<!DOCTYPE html><html><body>
            <button id="confirm-b" onclick="document.getElementById('b-res').innerText='B_DONE';document.getElementById('b-res').setAttribute('data-b','1');">Confirm Page B</button>
            <div id="b-res">WAITING</div>
            </body></html>"""
        )

    @app.get("/reg/empty-page", response_class=HTMLResponse)
    async def reg_empty():
        return HTMLResponse("<!DOCTYPE html><html><body><h1>Empty</h1></body></html>")

    return app


@pytest.fixture(scope="module")
def reg_server():
    port = _find_free_port()
    app = _build_regression_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx.get(f"{base_url}/demo/", timeout=1.0).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    yield {"port": port, "base_url": base_url}

    server.should_exit = True
    thread.join(timeout=5.0)


@pytest.fixture
def reg_env(monkeypatch, tmp_path, reg_server):
    test_db = tmp_path / "reg_vector.db"
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(db_mod, "DB_FILE", test_db)
    monkeypatch.setattr(db_mod, "_wal_initialized", False)
    db_mod.init_db()

    monkeypatch.setattr(settings, "PORT", reg_server["port"])
    monkeypatch.setattr(settings, "BROWSER_HEADLESS", True)
    monkeypatch.setattr(settings, "ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setattr(settings, "PLANNER_MODE", "deterministic")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")

    httpx.post(f"{reg_server['base_url']}/reg/reset", timeout=2.0)
    return reg_server["base_url"]


async def _run_plan(
    monkeypatch,
    steps: List[ActionStep],
    allowed_domains: List[str],
    task: str = "Regression task",
    gemini_key: str = "",
    replanner_cls=None,
) -> Dict[str, Any]:
    from app import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod.settings, "GEMINI_API_KEY", gemini_key)

    class PlanStub:
        async def create_plan(self, task, allowed_domains=None, demo_mode=False):
            return ActionPlan(task=task, reasoning="Regression test plan", allowed_domains=allowed_domains or ["127.0.0.1"], steps=steps)

    monkeypatch.setattr(orch_mod, "MockPlanner", PlanStub)
    if replanner_cls is not None:
        monkeypatch.setattr(orch_mod, "GeminiPlanner", replanner_cls)

    orch = MissionOrchestrator()
    req = MissionCreateRequest(
        task=task,
        allowed_domains=allowed_domains,
        require_approval_for_high_risk=False,
        force_execution_method="browser",
        demo_mode=False,
    )
    mid = f"msn_reg_{int(time.time() * 1000)}_{len(orch.active_missions)}"
    orch.active_missions[mid] = {
        "id": mid,
        "task": task,
        "status": "queued",
        "allowed_domains": list(allowed_domains),
        "require_approval_for_high_risk": False,
        "demo_mode": False,
        "steps": [],
        "events": [],
        "extracted_data": [],
        "artifacts": [],
        "approval_granted": False,
        "paused": False,
        "cancelled": False,
    }
    await asyncio.wait_for(orch.run_pipeline(mid, req), timeout=45.0)
    m = orch.active_missions[mid]
    m["_events"] = db_mod.Database.get_events(mid)
    return m


# ==============================================================================
# 1. API EXECUTION REGRESSION TESTS
# ==============================================================================


@pytest.mark.asyncio
async def test_api_step_success_and_secret_redaction(reg_env, monkeypatch):
    base_url = reg_env
    steps = [
        ActionStep(
            step_id="api_get",
            action_type="api_operation",
            intent="Fetch filtered item via GET",
            input_value=f"{base_url}/reg/api/ok",
            verification_method="api_status",
            verification_target="200",
            metadata={"method": "GET", "params": {"q": "vector"}, "headers": {"Authorization": "Bearer super-secret-token"}},
        ),
        ActionStep(
            step_id="api_post",
            action_type="api_operation",
            intent="Create item via POST",
            input_value=f"{base_url}/reg/api/create",
            verification_method="api_status",
            verification_target="201",
            metadata={"method": "POST", "json": {"name": "widget"}},
        ),
    ]
    m = await _run_plan(monkeypatch, steps, allowed_domains=["127.0.0.1"])
    assert m["status"] == "completed"
    assert m["summary_report"]["api_steps_count"] == 2
    assert m["summary_report"]["browser_steps_count"] == 0
    assert m["extracted_data"][0]["q"] == "vector"
    assert m["extracted_data"][0]["auth_seen"] is True
    assert m["extracted_data"][1]["created"] is True
    # Ensure secret Authorization token is redacted in events
    events_dump = json.dumps(m["_events"])
    assert "super-secret-token" not in events_dump
    assert "[REDACTED]" in events_dump


@pytest.mark.asyncio
async def test_api_step_validation_rejections(reg_env):
    base_url = reg_env

    # Unsupported HTTP method
    res_method = await ExecutionRouter.execute_api_step(
        ActionStep(step_id="a1", action_type="api_operation", intent="TRACE call", input_value=f"{base_url}/reg/api/ok", metadata={"method": "TRACE"}),
        allowed_domains=["127.0.0.1"],
    )
    assert res_method["status"] == "rejected"
    assert "unsupported http method" in res_method["error"].lower()

    # Invalid URL
    res_url = await ExecutionRouter.execute_api_step(
        ActionStep(step_id="a2", action_type="api_operation", intent="Bad URL", input_value="not-a-valid-url"),
        allowed_domains=["127.0.0.1"],
    )
    assert res_url["status"] == "rejected"

    # Disallowed domain
    res_dom = await ExecutionRouter.execute_api_step(
        ActionStep(step_id="a3", action_type="api_operation", intent="External domain", input_value="https://unauthorized.example.com/data"),
        allowed_domains=["127.0.0.1"],
    )
    assert res_dom["status"] == "rejected"

    # SSRF internal/metadata IP & loopback under wildcard '*'
    for ssrf_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.50/admin",
        "http://127.0.0.1:8000/api/health",
    ):
        res_ssrf = await ExecutionRouter.execute_api_step(
            ActionStep(step_id="a_ssrf", action_type="api_operation", intent="SSRF probe", input_value=ssrf_url),
            allowed_domains=["*"],
            demo_mode=False,
        )
        assert res_ssrf["status"] == "rejected"

    # SSRF redirect target blocked
    res_redir = await ExecutionRouter.execute_api_step(
        ActionStep(step_id="a_redir", action_type="api_operation", intent="Redirect SSRF", input_value=f"{base_url}/reg/api/redirect-ssrf"),
        allowed_domains=["127.0.0.1"],
    )
    assert res_redir["status"] == "rejected"
    assert "169.254.169.254" in res_redir["error"]


@pytest.mark.asyncio
async def test_api_step_http_400_429_503_timeout_and_exhaustion(reg_env, monkeypatch):
    base_url = reg_env

    # 1. HTTP 400: permanent client error -> NO retry
    m_400 = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="s400", action_type="api_operation", intent="Call 400", input_value=f"{base_url}/reg/api/bad-request", retry_policy=2, verification_method="api_status")],
        allowed_domains=["127.0.0.1"],
    )
    assert m_400["status"] == "failed"
    assert m_400["summary_report"]["retry_count"] == 0
    assert m_400["steps"][0]["failure_classification"] == "fatal"

    # 2. HTTP 429 with Retry-After -> retries and succeeds
    m_429 = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="s429", action_type="api_operation", intent="Call 429", input_value=f"{base_url}/reg/api/rate-limit", retry_policy=2, verification_method="api_status")],
        allowed_domains=["127.0.0.1"],
    )
    assert m_429["status"] == "completed"
    assert m_429["summary_report"]["retry_count"] == 1
    ev_types_429 = [e["event_type"] for e in m_429["_events"]]
    assert ev_types_429.index("failure_classified") < ev_types_429.index("retry_decision") < ev_types_429.index("retry_started") < ev_types_429.index("recovery_succeeded")

    # 3. HTTP 503 -> retries and succeeds
    m_503 = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="s503", action_type="api_operation", intent="Call 503", input_value=f"{base_url}/reg/api/flaky-503", retry_policy=2, verification_method="api_status")],
        allowed_domains=["127.0.0.1"],
    )
    assert m_503["status"] == "completed"
    assert m_503["summary_report"]["retry_count"] == 1

    # 4. Always 503 -> retry exhaustion
    m_exh = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="sexhaust", action_type="api_operation", intent="Always 503", input_value=f"{base_url}/reg/api/always-503", retry_policy=2, verification_method="api_status")],
        allowed_domains=["127.0.0.1"],
    )
    assert m_exh["status"] == "failed"
    assert m_exh["summary_report"]["retry_count"] == 2
    assert any(e["event_type"] == "recovery_exhausted" for e in m_exh["_events"])

    # 5. Non-idempotent POST 503 -> MUST NOT retry
    m_post = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="spost", action_type="api_operation", intent="POST without idempotency key", input_value=f"{base_url}/reg/api/non-idempotent-503", retry_policy=2, verification_method="api_status", metadata={"method": "POST", "json": {"x": 1}})],
        allowed_domains=["127.0.0.1"],
    )
    assert m_post["status"] == "failed"
    assert m_post["summary_report"]["retry_count"] == 0

    # 6. Timeout on slow API endpoint -> transient_network + bounded retry exhaustion
    m_to = await _run_plan(
        monkeypatch,
        [ActionStep(step_id="sto", action_type="api_operation", intent="Slow endpoint timeout", input_value=f"{base_url}/reg/api/slow", timeout_ms=500, retry_policy=1, verification_method="api_status")],
        allowed_domains=["127.0.0.1"],
    )
    assert m_to["status"] == "failed"
    assert m_to["summary_report"]["retry_count"] == 1
    assert any(e["event_type"] == "recovery_exhausted" for e in m_to["_events"])


# ==============================================================================
# 2. STALE LOCATOR, AMBIGUITY & UNCERTAIN OUTCOME REGRESSION TESTS
# ==============================================================================


@pytest.mark.asyncio
async def test_stale_locator_ambiguous_selectors_and_navigation_change(reg_env, monkeypatch):
    base_url = reg_env

    # 1. Valid original locator succeeds with 0 retries
    m_valid = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/reg/stale-page", verification_method="url_match", verification_target="/reg/stale-page"),
            ActionStep(step_id="s2", action_type="click", intent="Click checkout button", target_locator_value="#checkout-v2", verification_method="element_present", verification_target="#out[data-ok='1']"),
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m_valid["status"] == "completed"
    assert m_valid["summary_report"]["retry_count"] == 0

    # 2. Changed locator (#checkout-v1 -> #checkout-v2) recovers unambiguously via DOMInspector
    m_stale = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/reg/stale-page", verification_method="url_match", verification_target="/reg/stale-page"),
            ActionStep(step_id="s2", action_type="click", intent="Click checkout order button", target_locator_value="#checkout-v1", verification_method="element_present", verification_target="#out[data-ok='1']"),
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m_stale["status"] == "completed"
    assert m_stale["summary_report"]["retry_count"] == 1
    assert m_stale["steps"][1]["target_locator_value"] == "#checkout-v2"
    assert m_stale["steps"][1]["original_locator_value"] == "#checkout-v1"
    ev_types = [e["event_type"] for e in m_stale["_events"]]
    assert "inspection_completed" in ev_types
    assert "retry_started" in ev_types
    assert "recovery_succeeded" in ev_types

    # 3. Ambiguous multi-match selector on /demo/edge-cases MUST be rejected by SafetyGate and halt in needs_input
    m_ambig = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open edge cases", input_value=f"{base_url}/demo/edge-cases", verification_method="url_match", verification_target="/demo/edge-cases"),
            ActionStep(step_id="s2", action_type="click", intent="Click ambiguous terminate button", target_locator_value=".ambiguous-action-btn"),
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m_ambig["status"] == "needs_input"
    assert m_ambig["needs_input_action"] == "clarify_target"

    # 4. Ambiguous refreshed candidates during stale-locator resolution MUST NOT guess — halts in needs_input
    m_ambig_stale = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open ambiguous stale page", input_value=f"{base_url}/reg/ambiguous-stale", verification_method="url_match", verification_target="/reg/ambiguous-stale"),
            ActionStep(step_id="s2", action_type="click", intent="Click Save Draft button", target_locator_value="#save-missing"),
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m_ambig_stale["status"] == "needs_input"
    assert m_ambig_stale["needs_input_action"] == "clarify_target"

    # 5. Page navigation invalidates original locator -> DOM reinspection finds target on new page or replans
    class NavReplanner:
        async def replan_on_failure(self, task, failed_step_id, failure_reason, current_page=None, allowed_domains=None):
            assert current_page is not None and "/reg/nav-page-b" in current_page.url
            return ActionPlan(
                task=task,
                reasoning="Adapt to page B after navigation",
                allowed_domains=["127.0.0.1"],
                steps=[
                    ActionStep(step_id="r1", action_type="click", intent="Confirm on Page B", target_locator_value="#confirm-b", verification_method="element_present", verification_target="#b-res[data-b='1']")
                ],
            )

    m_nav = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open Page A", input_value=f"{base_url}/reg/nav-page-a", verification_method="url_match", verification_target="/reg/nav-page-a"),
            ActionStep(step_id="s2", action_type="click", intent="Navigate to Page B", target_locator_value="#go-b", verification_method="url_match", verification_target="/reg/nav-page-b"),
            ActionStep(step_id="s3", action_type="click", intent="Click old Page A action", target_locator_value="#page-a-btn"),
        ],
        allowed_domains=["127.0.0.1"],
        gemini_key="reg-replan-key",
        replanner_cls=NavReplanner,
    )
    assert m_nav["status"] == "completed"
    assert m_nav["summary_report"]["replanning_count"] == 1

    # 6. Target disappears completely and replanning fails safely
    class FailingReplanner:
        async def replan_on_failure(self, task, failed_step_id, failure_reason, current_page=None, allowed_domains=None):
            return ActionPlan(
                task=task,
                reasoning="Attempt missing fallback",
                allowed_domains=["127.0.0.1"],
                steps=[ActionStep(step_id="r1", action_type="click", intent="Missing fallback", target_locator_value="#still-missing")],
            )

    m_gone = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open empty page", input_value=f"{base_url}/reg/empty-page", verification_method="url_match", verification_target="/reg/empty-page"),
            ActionStep(step_id="s2", action_type="click", intent="Click disappeared button", target_locator_value="#disappeared-btn"),
        ],
        allowed_domains=["127.0.0.1"],
        gemini_key="reg-replan-key",
        replanner_cls=FailingReplanner,
    )
    assert m_gone["status"] == "failed"
    assert any(e["event_type"] == "recovery_exhausted" for e in m_gone["_events"])


@pytest.mark.asyncio
async def test_uncertain_outcome_non_idempotent_recheck_prevents_duplicate_action(reg_env, monkeypatch):
    """
    If a high-risk/non-idempotent action times out or loses its response AFTER
    mutating the page, OutcomeVerifier rechecks the state and recovers WITHOUT
    re-executing the non-idempotent click.
    """
    from app import orchestrator as orch_mod

    base_url = reg_env
    exec_calls = {"click": 0}

    class UncertainOutcomeExecutor:
        def __init__(self, *args, **kwargs):
            self.page = object()

        async def initialize(self):
            return None

        def stop_streaming(self):
            return None

        async def close(self):
            return None

        def bring_to_foreground(self):
            return None

        async def capture_frame(self):
            return None

        async def execute_step(self, step, **kwargs):
            exec_calls["click"] += 1
            return {
                "success": False,
                "status": "failed",
                "error": "Timeout waiting for click response",
                "failure_classification": "element_not_ready",
                "outcome_uncertain": True,
            }

    async def fake_verify(step, page=None, execution_result=None, artifact_path=None):
        return {"verified": True, "strategy": "element_present", "evidence": {"receipt": "REQ-99281"}}

    monkeypatch.setattr(orch_mod, "PlaywrightExecutor", UncertainOutcomeExecutor)
    monkeypatch.setattr(orch_mod.OutcomeVerifier, "verify_step_outcome", staticmethod(fake_verify))

    m = await _run_plan(
        monkeypatch,
        [
            ActionStep(
                step_id="submit_once",
                action_type="click",
                intent="Submit payment order",
                target_locator_value="#pay-btn",
                risk_classification="high",
                retry_policy=2,
                verification_method="element_present",
                verification_target="#receipt-id",
            )
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert exec_calls["click"] == 1  # Never re-executed!
    assert m["status"] == "completed"
    assert m["summary_report"]["retry_count"] == 0
    assert any(e["event_type"] == "recovery_succeeded" for e in m["_events"])



# ==============================================================================
# 3. INDEPENDENT POST-FIX SECURITY & EDGE-CASE AUDIT REGRESSION TESTS
# ==============================================================================


@pytest.mark.asyncio
async def test_ssrf_obfuscated_ip_and_browser_redirect_bypasses_blocked(reg_env):
    base_url = reg_env
    bypass_urls = [
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/admin",
        "http://[::ffff:10.0.0.1]/internal",
        "http://0.0.0.0:8000/api/health",
        "http://[::]:8000/api/health",
        "http://2852039166/latest/meta-data/",
        "http://0x7f000001/admin",
        "http://0177.0.0.1/admin",
        "http://api.github.com@169.254.169.254/",
        "",
    ]
    for bad_url in bypass_urls:
        assert SafetyGate.is_url_allowed(bad_url, ["*"], demo_mode=False) is False, f"SSRF bypass allowed: {bad_url}"

    # Browser navigate post-redirect SSRF check (302 from 127.0.0.1 -> 169.254.169.254)
    executor = PlaywrightExecutor(headless=True)
    await executor.initialize()
    try:
        res = await executor.execute_step(
            ActionStep(
                step_id="nav_redir_ssrf",
                action_type="navigate",
                intent="Follow redirect to metadata IP",
                input_value=f"{base_url}/reg/api/redirect-ssrf",
            ),
            mission_id="m_ssrf_redir",
            allowed_domains=["127.0.0.1"],
            demo_mode=False,
        )
        assert res["success"] is False
        assert res["status"] == "rejected"
        assert "169.254.169.254" in res["error"]
        assert executor.page.url == "about:blank"
    finally:
        await executor.close()


@pytest.mark.asyncio
async def test_secret_redaction_in_query_params_json_input_and_db(reg_env, monkeypatch):
    base_url = reg_env
    json_payload = json.dumps({
        "url": f"{base_url}/reg/api/ok?token=secret-query-tok&api_key=secret-key-val",
        "method": "GET",
        "headers": {"Authorization": "Bearer json-bearer-secret"},
    })
    m = await _run_plan(
        monkeypatch,
        [
            ActionStep(
                step_id="secret_step",
                action_type="api_operation",
                intent="Call endpoint with sensitive query & JSON secrets",
                input_value=json_payload,
                verification_method="api_status",
            )
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m["status"] == "completed"
    saved_mission = db_mod.Database.get_mission(m["id"])
    all_persisted = json.dumps({"mission": saved_mission, "events": m["_events"]})
    assert "secret-query-tok" not in all_persisted
    assert "secret-key-val" not in all_persisted
    assert "json-bearer-secret" not in all_persisted
    assert "[REDACTED]" in all_persisted


@pytest.mark.asyncio
async def test_non_idempotent_click_no_internal_duplicate_and_retry_policy_zero(reg_env, monkeypatch):
    base_url = reg_env

    # 1. Verify PlaywrightExecutor.click does NOT perform silent 2nd/3rd click on non-idempotent failure
    executor = PlaywrightExecutor(headless=True)
    await executor.initialize()
    try:
        await executor.execute_step(
            ActionStep(step_id="nav_s", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/reg/stale-page"),
            mission_id="m_no_dup",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
        )
        click_calls = {"count": 0}
        real_locator_fn = executor.page.locator

        class SpyLocator:
            def __init__(self, inner):
                self._inner = inner

            @property
            def first(self):
                return SpyLocator(self._inner.first)

            async def count(self):
                return await self._inner.count()

            async def is_visible(self):
                return await self._inner.is_visible()

            async def is_enabled(self):
                return await self._inner.is_enabled()

            async def scroll_into_view_if_needed(self, **kwargs):
                return await self._inner.scroll_into_view_if_needed(**kwargs)

            async def get_attribute(self, *args, **kwargs):
                return await self._inner.get_attribute(*args, **kwargs)

            def locator(self, *args, **kwargs):
                return SpyLocator(self._inner.locator(*args, **kwargs))

            async def click(self, **kwargs):
                click_calls["count"] += 1
                raise TimeoutError("Simulated timeout after click dispatch")

            async def dispatch_event(self, *args, **kwargs):
                click_calls["count"] += 1
                return None

        monkeypatch.setattr(executor.page, "locator", lambda sel: SpyLocator(real_locator_fn(sel)))
        res_click = await executor.execute_step(
            ActionStep(
                step_id="high_risk_click",
                action_type="click",
                intent="Submit financial payment",
                target_locator_value="#checkout-v2",
                risk_classification="high",
            ),
            mission_id="m_no_dup",
            allowed_domains=["127.0.0.1"],
            demo_mode=True,
            approval_granted=True,
        )
        assert res_click["success"] is False
        assert click_calls["count"] == 1  # Strictly 1 attempt, no internal retry/dispatch_event!
        assert res_click["outcome_uncertain"] is True
    finally:
        await executor.close()

    # 2. Verify retry_policy=0 disables stale-locator DOM reinspection retry
    m_zero = await _run_plan(
        monkeypatch,
        [
            ActionStep(step_id="s1", action_type="navigate", intent="Open stale page", input_value=f"{base_url}/reg/stale-page", verification_method="url_match", verification_target="/reg/stale-page"),
            ActionStep(step_id="s2", action_type="click", intent="Click checkout order button", target_locator_value="#checkout-v1", retry_policy=0),
        ],
        allowed_domains=["127.0.0.1"],
    )
    assert m_zero["status"] == "failed"
    assert m_zero["summary_report"]["retry_count"] == 0


def test_http_date_retry_after_and_websocket_event_contract(reg_env, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from fastapi.testclient import TestClient
    from app.adapters.github_adapter import _parse_retry_after
    from app.main import app

    # 1. RFC 7231 HTTP-date Retry-After parsing
    future_dt = datetime.now(timezone.utc) + timedelta(seconds=12)
    parsed_delta = _parse_retry_after({"retry-after": format_datetime(future_dt, usegmt=True)})
    assert parsed_delta is not None
    assert 8.0 <= parsed_delta <= 14.0

    # 2. WebSocket /ws/missions/{id} replays valid MissionEvent schema expected by frontend
    base_url = reg_env
    mission_id = "msn_ws_contract_test"
    db_mod.Database.save_mission({
        "id": mission_id,
        "task": "WS contract check",
        "status": "completed",
        "allowed_domains": ["127.0.0.1"],
    })
    for ev_type, cat in (
        ("api_action_started", "api"),
        ("retry_started", "recovery"),
        ("recovery_succeeded", "recovery"),
        ("api_action_completed", "api"),
    ):
        db_mod.Database.save_event({
            "id": f"ev_{ev_type}",
            "mission_id": mission_id,
            "step_id": "step_1",
            "event_type": ev_type,
            "category": cat,
            "message": f"Test {ev_type}",
            "details": {"attempt": 1},
        })

    client = TestClient(app)
    with client.websocket_connect(f"/ws/missions/{mission_id}") as ws:
        received = [ws.receive_json() for _ in range(4)]
    assert [r["event_type"] for r in received] == [
        "api_action_started",
        "retry_started",
        "recovery_succeeded",
        "api_action_completed",
    ]
    for r in received:
        for key in ("id", "mission_id", "step_id", "event_type", "category", "message", "details", "timestamp"):
            assert key in r


@pytest.mark.asyncio
async def test_mock_planner_demo_uses_dynamic_port_and_respects_strict_allowlist(monkeypatch):
    from app.planner.mock_planner import MockPlanner

    monkeypatch.setattr(settings, "PORT", 10421)
    planner = MockPlanner()

    # Even with demo_mode=False and wildcard allowlist (as on Render), built-in procurement plan
    # must target 127.0.0.1:$PORT (never hardcoded localhost:8000) and include 127.0.0.1.
    plan = await planner.create_plan(
        "Fill procurement requisition form and submit",
        allowed_domains=["*"],
        demo_mode=False,
    )
    assert plan.steps[0].input_value == "http://127.0.0.1:10421/demo/form"
    assert "127.0.0.1" in plan.allowed_domains
    res = await SafetyGate.validate_action(
        plan.steps[0], page=None, allowed_domains=plan.allowed_domains, demo_mode=False
    )
    assert res.can_proceed is True

    # Strict custom allowlists without '*' or loopback must still reject 127.0.0.1.
    strict_plan = await planner.create_plan(
        "Fill procurement requisition form and submit",
        allowed_domains=["example.com"],
        demo_mode=False,
    )
    assert strict_plan.allowed_domains == ["example.com"]
    strict_res = await SafetyGate.validate_action(
        strict_plan.steps[0], page=None, allowed_domains=strict_plan.allowed_domains, demo_mode=False
    )
    assert strict_res.can_proceed is False
    assert strict_res.verdict == "rejected"
    assert "allowlist" in (strict_res.rejection_reason or "").lower()
