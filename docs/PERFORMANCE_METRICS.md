# VECTOR — Independent Post-Fix Engineering Audit & Performance Metrics

**Audit Date:** 2026-12-18  
**Repository:** `c:\Users\Kartik\Desktop\Project\Vector`  
**Audit Method:** Independent line-by-line source inspection, security/SSRF bypass probing, frontend/backend WebSocket contract check, metric deduplication audit, and full-suite re-execution.

---

## 1. Independently Verified Metrics

| Metric | Verified Result | Audit Notes & Denominator Traceability |
|---|---:|---|
| Distinct tested action types | **13 / 13** | All 13 declared `ActionType` values in `actions.py` executed in `test_action_coverage_all_declared_types` (`11` real browser/API/orchestrator + `2` controlled fixtures: `launch_app` via local `web_fallback`, `system_command` via isolated `tmp_path`). |
| E2E task expectations (`T01`–`T14`) | **14 / 14 (100.0%)** | `12` reached `completed`, `1` (`T09`) reached `needs_input` clarification as expected, `1` (`T11`) is a negative guardrail rejection (`final_status == "failed"`). |
| E2E completed positive tasks (`T01`–`T08`, `T10`, `T12`–`T14`) | **12 / 12 (100.0%)** | Excludes `T09` (`needs_input`) and `T11` (negative guardrail test) so expected rejections are not conflated with completed tasks. |
| First-attempt operational success rate | **11 / 13 (84.62%)** | `T01`–`T10`, `T14` succeeded on attempt 1; `T12` & `T13` required 1 recovery retry each. (If `T11` expected safe rejection is included: `12 / 14 = 85.71%`). |
| Benchmark recovery suite (`REC-01`..`REC-05`) | **3 / 5 (60.0%)** | `REC-01` (DOM refresh `1/1`), `REC-02` (adaptive replan `1/1`), `REC-03` (HTTP 503 retry `1/1`); `REC-04` & `REC-05` intentional unrecoverable failures; `REC-06` CAPTCHA halt excluded (`entered_recovery=False`). |
| Step-level retry (deduplicated unique scenarios) | **5 / 7 (71.43%)** | **Audit correction:** Previous `7/9` figure double-counted `T12`/`REC-01` (`/bench/stale-locator`) and `T13`/`REC-03` (`/bench/flaky`). Deduplicated unique scenarios (`T12`/`REC-01`, `T13`/`REC-03`, `m_stale`, `s429`, `s503`, `sexhaust`, `sto`): `5/5` recoverable succeeded, `2` intentional exhaustions failed safely. |
| Adaptive replanning (deduplicated unique scenarios) | **2 / 5 (40.0%)** | `REC-02` & `m_nav` recovered; `REC-04`, `REC-05`, `m_gone` tested permanent/unrecoverable failures (deterministic `GeminiPlanner.replan_on_failure` stub). |
| Full test suite (backend + frontend E2E) | **80 passed, 0 failed, 4 skipped** (`84` collected) | `python -m pytest backend/tests -v` (`test_live_scenarios.py` skipped without live server on `:8000`). |
| Frontend Playwright E2E suite | **5 passed, 0 failed** | `python -m pytest backend/tests/test_frontend_e2e.py -v -s` against compiled `frontend/dist` (`vite v6.4.6`, `npm audit` `0` vulnerabilities). |

---

## 2. Audit Findings: Incorrect Claims & Newly Discovered Defects Fixed

### A. Metric & Benchmark Integrity Findings
1. **Double-Counting in Previous `7/9` Step-Level Retry Metric:**
   - `T12` (`test_e2e_task_success_benchmark`) and `REC-01` (`test_retry_and_recovery_benchmark`) executed the exact same `/bench/stale-locator` scenario.
   - `T13` (`test_e2e_task_success_benchmark`) and `REC-03` (`test_retry_and_recovery_benchmark`) executed the exact same `/bench/flaky` HTTP 503 scenario.
   - **Corrected deduplicated rate:** **5 / 7 (71.43%)** unique step-level recovery scenarios.
2. **Conflation of Negative Guardrail Test (`T11`) in `14/14` Task Success Rate:**
   - `T11` ends with `status == "failed"` (safe `SafetyGate` rejection on `#phantom-non-existent-button-xyz`). It is now explicitly separated from the **12 / 12** completed positive functional tasks (`13 / 13` operational tasks including `T09` `needs_input`).
3. **`T14` Timeout Floor Masking:**
   - `T14` passes `timeout_ms=500` on a `1500ms` slow render, which passes on attempt 1 because `OutcomeVerifier` enforces a `2500ms` minimum `wait_for_selector` floor.
4. **External CDN Dependency in Demo Site (`demo_site/server.py`):**
   - `COMMON_HEAD` includes `<script src="https://cdn.tailwindcss.com"></script>`, which caused 1 transient timeout on `T03` during an earlier combined run (`task-287`) before passing cleanly on re-run (`task-298`).

### B. Security, Safety & Correctness Defects Discovered and Fixed
1. **SSRF & IP Obfuscation Bypasses in `SafetyGate.is_url_allowed()`** ([safety_gate.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/guardrails/safety_gate.py)):
   - **Previously allowed (`True`) under `allowed_domains=["*"]`:** IPv4-mapped IPv6 `http://[::ffff:169.254.169.254]/latest/meta-data/`, unspecified `http://0.0.0.0:8000/api` & `http://[::]/api`, decimal IP `http://2852039166/`, hex IP `http://0x7f000001/`, and empty URL `""`.
   - **Fix:** Added `_normalize_ip_literal()` (unwrapping `ipv4_mapped`, normalizing via `socket.inet_aton`), blocked `is_unspecified`/`is_private`/`is_link_local`/`is_multicast`/`is_reserved`, rejected URL userinfo credentials, and rejected empty URLs.
2. **Playwright Navigation 302 Redirect SSRF** ([playwright_executor.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/executor/playwright_executor.py)):
   - **Previously:** Chromium followed `302 -> http://169.254.169.254/latest/meta-data/` during `page.goto()`, attempting an actual metadata connection and failing with timeout instead of `rejected`.
   - **Fix:** Added a pre-connect `_nav_redirect_guard` using `route.fetch(max_redirects=0)` on navigation requests, aborting disallowed redirect targets before Chromium connects (`status="rejected"`).
3. **Silent Duplicate Click on Non-Idempotent Failure** ([playwright_executor.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/executor/playwright_executor.py)):
   - **Previously:** `click` caught exceptions and immediately retried `locator.click()` and `locator.dispatch_event("click")` inside the same `execute_step()` call—even for `high`/`critical` risk actions.
   - **Fix:** Checked `RecoveryEngine.is_idempotent_step(step)` in the `except` handler and refused silent internal retries on non-idempotent clicks.
4. **Secret Query-Parameter & JSON `input_value` Leakage** ([orchestrator.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/orchestrator.py), [safety_gate.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/guardrails/safety_gate.py), [router.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/adapters/router.py)):
   - **Previously:** URLs with `?token=...&api_key=...` and JSON-string `input_value` with `headers.Authorization` leaked unredacted into `plan_json` and `mission_events`.
   - **Fix:** Added `SafetyGate.redact_url()` and `redact_text_secrets()` and enhanced `MissionOrchestrator._sanitize_step_dict()`.
5. **`retry_policy=0` Bypass in Stale-Locator Recovery & Replanned High-Risk Approval Bypass** ([orchestrator.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/orchestrator.py)):
   - **Fix:** Replaced `max(1, min(int(step.retry_policy), 3))` with `max(0, min(int(step.retry_policy), 3))` and reset `mission["approval_granted"] = False` if adaptive replanning introduces a `high`/`critical` or `request_approval` step.
6. **RFC 7231 HTTP-Date `Retry-After` Parsing** ([github_adapter.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/adapters/github_adapter.py)):
   - **Fix:** Added `email.utils.parsedate_to_datetime` fallback in `_parse_retry_after()`.
7. **Frontend WebSocket, Reconnect & Security Build Fixes** ([App.tsx](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/App.tsx), [MissionGraph.tsx](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/components/MissionGraph.tsx), [websocket.ts](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/services/websocket.ts), [CommandDeck.tsx](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/components/CommandDeck.tsx), [Header.tsx](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/components/Header.tsx), [ActionInspector.tsx](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/src/components/ActionInspector.tsx), [package-lock.json](file:///c:/Users/Kartik/Desktop/Project/Vector/frontend/package-lock.json)):
   - **Fixed:** Added WS handlers for `api_action_*`, `failure_classified`, `retry_decision`, `retry_started`, `recovery_succeeded`, and `recovery_exhausted`; preserved `retrying` across retry attempts; added bounded WS auto-reconnect on non-`1000` closes with replay deduplication and `activeMissionIdRef` mission isolation; removed duplicate `case 'retrying':` in `MissionGraph.tsx`; patched all 3 `npm audit` devDependency advisories (`vite` `6.4.6`, `postcss-selector-parser` `6.1.6`, `semver` `6.3.2`) to `0` vulnerabilities.

---

## 3. Test Suites & Exact Reproduction Commands

| Suite | Command | Result | Duration |
|---|---|---|---:|
| Regression & Security Audit Suite | `python -m pytest backend/tests/test_api_and_recovery_regression.py -v` | **9 passed** (0 failed) | `60.32s` |
| Controlled E2E Benchmark | `python -m pytest backend/tests/test_performance_benchmark.py -v -s` | **4 passed** (0 failed) | `125.70s` |
| Frontend Playwright E2E Suite | `python -m pytest backend/tests/test_frontend_e2e.py -v -s` | **5 passed** (0 failed) | `26.85s` |
| Full Suite (Backend + Frontend E2E) | `python -m pytest backend/tests -v` | **80 passed, 0 failed, 4 skipped** (`84` collected) | `198.30s` |

- **New Audit Regression Tests Added in [test_api_and_recovery_regression.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/tests/test_api_and_recovery_regression.py):**
  - `test_ssrf_obfuscated_ip_and_browser_redirect_bypasses_blocked` (PASSED)
  - `test_secret_redaction_in_query_params_json_input_and_db` (PASSED)
  - `test_non_idempotent_click_no_internal_duplicate_and_retry_policy_zero` (PASSED)
  - `test_http_date_retry_after_and_websocket_event_contract` (PASSED)

---

## 4. Remaining Limitations

1. **Live Cloud Deployment & Remote Origin Unverified:** Frontend TypeScript (`tsc -b`, `tsc --strict`, `--noUnusedLocals`), `vite v6.4.6` production build, `npm audit` (`0` vulnerabilities), and `5/5` headless Chromium Playwright E2E + WebSocket tests ([test_frontend_e2e.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/tests/test_frontend_e2e.py)) passed locally against `backend.app.main:app`, while live Render/Vercel production deployment endpoints remain unprobed here without remote credentials.
2. **Live Gemini API Unverified:** `GEMINI_API_KEY` is unset; adaptive replanning used a deterministic `GeminiPlanner.replan_on_failure` stub over real `DOMInspector`, `PlaywrightExecutor`, and `OutcomeVerifier`.
3. **External Live Sites & Native Desktop GUI Spawning:** Avoided for deterministic control (`launch_app` tested via local `web_fallback`; `system_command` tested in isolated `tmp_path`).
4. **Live Server Tests Skipped:** The 4 tests in [test_live_scenarios.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/tests/test_live_scenarios.py) are skipped when no server is running at `http://127.0.0.1:8000`.
5. **External Tailwind CDN in Demo Site:** [demo_site/server.py](file:///c:/Users/Kartik/Desktop/Project/Vector/backend/app/demo_site/server.py) loads `https://cdn.tailwindcss.com`, which introduces external network sensitivity to `/demo/*` page loads.
