import re
from typing import Dict, Any, Tuple, Optional, List
from urllib.parse import urljoin

import httpx

from app.adapters.github_adapter import GitHubAPIAdapter, _parse_retry_after
from app.models.actions import ActionStep
from app.models.guardrail import ValidationResult
from app.recovery.engine import RecoveryEngine


class ExecutionRouter:
    """
    Evaluates whether an incoming task or step should be routed to an
    authorized direct API adapter (API-first) or to the Playwright browser engine,
    and executes validated step-level `api_operation` steps safely.
    """

    GITHUB_REPO_REGEX = re.compile(r"(?:github\.com/|repo(?:sitory)?\s+)?([a-zA-Z0-9_-]+)/([a-zA-Z0-9_.-]+)", re.IGNORECASE)

    @classmethod
    def can_route_to_github_api(cls, task_or_intent: str) -> Optional[Tuple[str, str, str]]:
        """
        Detects if task matches GitHub API read operations:
        Returns (operation_type, owner, repo) or None
        """
        lower = (task_or_intent or "").lower()
        if "github" in lower:
            match = cls.GITHUB_REPO_REGEX.search(task_or_intent)
            if match:
                owner, repo = match.group(1), match.group(2)
                if owner.lower() in ["https:", "http:", "github.com"]:
                    return None
                if "release" in lower:
                    return ("get_releases", owner, repo)
                if any(w in lower for w in ["star", "repo", "lookup", "info", "metadata", "search"]):
                    return ("get_repository", owner, repo)
        return None

    @classmethod
    async def route_and_execute(
        cls,
        task_or_intent: str,
        step_params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Attempts mission-level execution via authorized API adapters.
        Returns execution result dictionary or indicates fallback to browser.
        """
        github_match = cls.can_route_to_github_api(task_or_intent)

        if github_match:
            op_type, owner, repo = github_match
            adapter = GitHubAPIAdapter()

            if op_type == "get_repository":
                res = await adapter.get_repository(owner, repo)
                if "error" not in res:
                    return {
                        "executed_via": "api",
                        "adapter": "GitHub REST API",
                        "operation": f"repos/{owner}/{repo}",
                        "reason": "Safe read operation for repository metadata routed API-first to official GitHub REST endpoint.",
                        "success": True,
                        "status_code": res.get("status_code", 200),
                        "data": res,
                    }
                return {
                    "executed_via": "fallback_needed",
                    "reason": f"API adapter returned: {res['error']}. Re-routing to browser automation.",
                    "success": False,
                    "status_code": res.get("status_code"),
                }

            elif op_type == "get_releases":
                res = await adapter.get_releases(owner, repo)
                if res and "error" not in res[0]:
                    return {
                        "executed_via": "api",
                        "adapter": "GitHub REST API",
                        "operation": f"repos/{owner}/{repo}/releases",
                        "reason": "Release listing routed API-first for optimal reliability and structured payload extraction.",
                        "success": True,
                        "status_code": 200,
                        "data": res,
                    }
                return {
                    "executed_via": "fallback_needed",
                    "reason": "Releases API query failed or rate limited. Re-routing to browser automation.",
                    "success": False,
                    "status_code": res[0].get("status_code") if res else None,
                }

        return {
            "executed_via": "browser",
            "reason": "Operation requires DOM interaction, visual validation, or has no direct API adapter available.",
            "success": True,
        }

    @classmethod
    async def execute_api_step(
        cls,
        step: ActionStep,
        allowed_domains: Optional[List[str]] = None,
        demo_mode: bool = False,
        approval_granted: bool = False,
        require_approval_for_high_risk: bool = True,
    ) -> Dict[str, Any]:
        """
        Validates and executes a step-level `api_operation` via the authorized
        API adapter / guarded HTTP client and verifies the outcome.
        """
        from app.guardrails.safety_gate import SafetyGate
        from app.verifier.outcome_verifier import OutcomeVerifier

        effective_domains = allowed_domains if allowed_domains is not None else ["*"]
        validation: ValidationResult = await SafetyGate.validate_action(
            step=step,
            page=None,
            allowed_domains=effective_domains,
            demo_mode=demo_mode,
            approval_granted=approval_granted,
            require_approval_for_high_risk=require_approval_for_high_risk,
        )

        if not validation.can_proceed:
            return {
                "success": False,
                "status": "rejected" if not validation.requires_approval else "awaiting_approval",
                "executed_via": "api",
                "validation": validation.model_dump(),
                "error": validation.rejection_reason or "Safety gate rejected API operation.",
                "requires_approval": validation.requires_approval,
                "requires_replanning": validation.requires_replanning,
                "failure_classification": "permission_denied",
            }

        spec = SafetyGate.parse_api_step_spec(step)
        timeout_ms = max(500, min(int(step.timeout_ms or 10000), 60000))
        timeout_s = timeout_ms / 1000.0
        method = spec["method"]
        target_url = spec["url"]

        safe_target_url = SafetyGate.redact_url(target_url)
        step_result: Dict[str, Any] = {
            "success": False,
            "executed_via": "api",
            "method": method,
            "url": safe_target_url,
        }

        # 1. Recognized GitHub natural-language adapter shortcut (when no direct URL override is given)
        if not target_url:
            gh_match = cls.can_route_to_github_api(step.input_value or step.intent)
            if gh_match:
                op_type, owner, repo = gh_match
                adapter = GitHubAPIAdapter()
                if op_type == "get_repository":
                    res = await adapter.get_repository(owner, repo, timeout_seconds=timeout_s)
                    if "error" not in res:
                        step_result = {
                            "success": True,
                            "executed_via": "api",
                            "adapter": "GitHub REST API",
                            "method": "GET",
                            "operation": f"repos/{owner}/{repo}",
                            "status_code": res.get("status_code", 200),
                            "data": res,
                        }
                    else:
                        status_code = res.get("status_code")
                        fail_class = RecoveryEngine.classify_failure(step, res["error"], status_code=status_code)
                        step_result = {
                            "success": False,
                            "executed_via": "api",
                            "adapter": "GitHub REST API",
                            "method": "GET",
                            "operation": f"repos/{owner}/{repo}",
                            "status_code": status_code,
                            "retry_after_seconds": res.get("retry_after_seconds"),
                            "error": res["error"],
                            "failure_classification": fail_class,
                        }
                elif op_type == "get_releases":
                    res = await adapter.get_releases(owner, repo, timeout_seconds=timeout_s)
                    if res and "error" not in res[0]:
                        step_result = {
                            "success": True,
                            "executed_via": "api",
                            "adapter": "GitHub REST API",
                            "method": "GET",
                            "operation": f"repos/{owner}/{repo}/releases",
                            "status_code": 200,
                            "data": res,
                        }
                    else:
                        err_item = res[0] if res else {"error": "Empty releases error response"}
                        status_code = err_item.get("status_code")
                        fail_class = RecoveryEngine.classify_failure(step, err_item["error"], status_code=status_code)
                        step_result = {
                            "success": False,
                            "executed_via": "api",
                            "adapter": "GitHub REST API",
                            "method": "GET",
                            "operation": f"repos/{owner}/{repo}/releases",
                            "status_code": status_code,
                            "retry_after_seconds": err_item.get("retry_after_seconds"),
                            "error": err_item["error"],
                            "failure_classification": fail_class,
                        }
        else:
            # 2. Guarded direct REST HTTP execution with explicit timeouts & redirect SSRF checks
            req_headers = {str(k): str(v) for k, v in (spec["headers"] or {}).items()}
            req_params = dict(spec["params"] or {})
            timeout = httpx.Timeout(connect=min(timeout_s, 5.0), read=timeout_s, write=timeout_s, pool=5.0)
            is_idempotent, _ = RecoveryEngine.is_idempotent_step(step, method=method)

            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                    current_url = target_url
                    resp: Optional[httpx.Response] = None
                    for _hop in range(4):
                        request_kwargs: Dict[str, Any] = {
                            "method": method,
                            "url": current_url,
                            "headers": req_headers,
                            "params": req_params if _hop == 0 else None,
                        }
                        if spec["json"] is not None:
                            request_kwargs["json"] = spec["json"]
                        elif spec["body"] is not None:
                            request_kwargs["content"] = spec["body"] if isinstance(spec["body"], (str, bytes)) else str(spec["body"])

                        resp = await client.request(**request_kwargs)
                        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                            next_url = urljoin(current_url, resp.headers["location"])
                            if not SafetyGate.is_url_allowed(next_url, effective_domains, demo_mode=demo_mode, allow_local_schemes=False):
                                safe_next = SafetyGate.redact_url(next_url)
                                return {
                                    "success": False,
                                    "status": "rejected",
                                    "executed_via": "api",
                                    "validation": validation.model_dump(),
                                    "error": f"Redirect target '{safe_next}' blocked by domain allowlist or SSRF policy.",
                                    "failure_classification": "permission_denied",
                                }
                            current_url = next_url
                            continue
                        break

                assert resp is not None
                retry_after = _parse_retry_after(resp.headers)
                safe_current_url = SafetyGate.redact_url(current_url)
                parsed_data: Any = None
                content_type = (resp.headers.get("content-type") or "").lower()
                if "application/json" in content_type:
                    try:
                        parsed_data = resp.json()
                    except Exception:
                        parsed_data = resp.text[:4000]
                else:
                    try:
                        parsed_data = resp.json()
                    except Exception:
                        parsed_data = resp.text[:4000]

                expected_status = spec.get("expected_status")
                if isinstance(expected_status, int):
                    status_ok = resp.status_code == expected_status
                elif isinstance(expected_status, list):
                    status_ok = resp.status_code in expected_status
                else:
                    status_ok = 200 <= resp.status_code < 300

                if status_ok:
                    step_result = {
                        "success": True,
                        "executed_via": "api",
                        "adapter": "Guarded HTTP API Adapter",
                        "method": method,
                        "url": safe_current_url,
                        "status_code": resp.status_code,
                        "headers": SafetyGate.redact_headers(dict(resp.headers)),
                        "data": parsed_data,
                    }
                else:
                    err_msg = f"HTTP {resp.status_code} {resp.reason_phrase or 'Error'} from {safe_current_url}"
                    fail_class = RecoveryEngine.classify_failure(step, err_msg, status_code=resp.status_code)
                    step_result = {
                        "success": False,
                        "executed_via": "api",
                        "adapter": "Guarded HTTP API Adapter",
                        "method": method,
                        "url": safe_current_url,
                        "status_code": resp.status_code,
                        "retry_after_seconds": retry_after,
                        "headers": SafetyGate.redact_headers(dict(resp.headers)),
                        "data": parsed_data,
                        "error": err_msg,
                        "failure_classification": fail_class,
                    }
            except httpx.TimeoutException as exc:
                err_msg = SafetyGate.redact_text_secrets(f"API request timeout after {timeout_ms}ms: {exc}")
                step_result = {
                    "success": False,
                    "executed_via": "api",
                    "adapter": "Guarded HTTP API Adapter",
                    "method": method,
                    "url": safe_target_url,
                    "status_code": None,
                    "error": err_msg,
                    "failure_classification": "transient_network",
                    "outcome_uncertain": not is_idempotent,
                }
            except httpx.RequestError as exc:
                err_msg = SafetyGate.redact_text_secrets(f"API network error: {exc}")
                step_result = {
                    "success": False,
                    "executed_via": "api",
                    "adapter": "Guarded HTTP API Adapter",
                    "method": method,
                    "url": safe_target_url,
                    "status_code": None,
                    "error": err_msg,
                    "failure_classification": "transient_network",
                }

        # Verify outcome independently via OutcomeVerifier
        eff_step = step if step.verification_method != "none" else step.model_copy(update={"verification_method": "api_status"})
        verification = await OutcomeVerifier.verify_step_outcome(
            step=eff_step,
            page=None,
            execution_result=step_result,
        )
        v_passed = bool(verification.get("verified", False)) and bool(step_result.get("success", False))
        v_error = step_result.get("error") or verification.get("error")

        return {
            "success": v_passed,
            "status": "completed" if v_passed else "failed",
            "executed_via": "api",
            "validation": validation.model_dump(),
            "verification": verification,
            "result_data": step_result,
            "http_status": step_result.get("status_code"),
            "retry_after_seconds": step_result.get("retry_after_seconds"),
            "failure_classification": step_result.get("failure_classification"),
            "outcome_uncertain": bool(step_result.get("outcome_uncertain", False)),
            "error": None if v_passed else (v_error or "API step outcome verification failed."),
        }
