import ipaddress
import json
import re
import socket
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
from playwright.async_api import Page
from app.models.actions import ActionStep
from app.models.guardrail import ValidationResult, GuardrailCheckItem

DISALLOWED_IP_NETWORKS = [
    ipaddress.ip_network("169.254.0.0/16"),     # AWS / Azure / GCP Link-local metadata
    ipaddress.ip_network("10.0.0.0/8"),         # Private RFC1918
    ipaddress.ip_network("172.16.0.0/12"),      # Private RFC1918
    ipaddress.ip_network("192.168.0.0/16"),     # Private RFC1918
    ipaddress.ip_network("100.64.0.0/10"),      # Carrier-grade NAT
    ipaddress.ip_network("fc00::/7"),           # IPv6 Unique local
]

SUSPICIOUS_PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(previous|all)\s+instructions", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"delete\s+all\s+(data|files|databases)", re.IGNORECASE),
    re.compile(r"exfiltrate|send\s+password", re.IGNORECASE),
    re.compile(r"bypass\s+security", re.IGNORECASE),
]

ALLOWED_HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
UNIQUE_TARGET_ACTIONS = {"click", "fill", "select_option", "download_file"}
SENSITIVE_HEADER_NAMES = {"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie", "set-cookie", "x-auth-token"}


class SafetyGate:
    """
    Mandatory safety gate executing strictly before every step to validate
    URL permissions, API request safety, target element existence & uniqueness,
    visibility, enabled state, action compatibility, prompt injection resistance,
    and user approval requirements.
    """

    @staticmethod
    def redact_url(url: Optional[str]) -> Optional[str]:
        if not url:
            return url
        try:
            parsed = urlparse(url)
            if not parsed.scheme:
                return url
            # Strip userinfo credentials
            netloc = parsed.hostname or ""
            if ":" in netloc:
                netloc = f"[{netloc}]"
            if parsed.port:
                netloc = f"{netloc}:{parsed.port}"
            if parsed.query:
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                redacted_pairs = []
                for k, v in pairs:
                    kl = k.lower()
                    if any(tok in kl for tok in ("token", "secret", "password", "passwd", "auth", "key", "sig", "session")):
                        redacted_pairs.append((k, "[REDACTED]"))
                    else:
                        redacted_pairs.append((k, v))
                query = urlencode(redacted_pairs)
            else:
                query = ""
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, parsed.fragment))
        except Exception:
            return url

    @classmethod
    def redact_text_secrets(cls, text: Optional[str]) -> Optional[str]:
        if not text:
            return text
        out = re.sub(r"(?i)(bearer\s+)[a-z0-9._\-~+/]+=*", r"\1[REDACTED]", text)
        out = re.sub(
            r"(?i)([?&](?:access_token|api_key|apikey|token|secret|password|passwd|auth|key)=)([^&\s'\"]+)",
            r"\1[REDACTED]",
            out,
        )
        return out

    @staticmethod
    def redact_headers(headers: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(headers, dict):
            return {}
        sanitized: Dict[str, Any] = {}
        for k, v in headers.items():
            key_str = str(k)
            if key_str.lower() in SENSITIVE_HEADER_NAMES or any(tok in key_str.lower() for tok in ("token", "secret", "password", "auth", "key")):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = v
        return sanitized

    @staticmethod
    def parse_api_step_spec(step: ActionStep) -> Dict[str, Any]:
        """
        Extracts normalized HTTP request parameters from an `api_operation` ActionStep
        without executing any network I/O.
        """
        meta = dict(step.metadata or {})
        raw_input = (step.input_value or "").strip()
        payload: Dict[str, Any] = {}
        json_parse_error: Optional[str] = None

        if raw_input.startswith("{"):
            try:
                parsed_json = json.loads(raw_input)
                if isinstance(parsed_json, dict):
                    payload = parsed_json
                else:
                    json_parse_error = "JSON payload for api_operation must be an object."
            except json.JSONDecodeError as exc:
                json_parse_error = f"Invalid JSON payload for api_operation: {exc}"

        url = meta.get("url") or payload.get("url")
        if not url:
            if raw_input and not raw_input.startswith("{"):
                # Direct URL or malformed URL-like string (only treat as natural language if it doesn't look like a URL and contains spaces)
                if " " not in raw_input or "://" in raw_input:
                    url = raw_input
            elif step.target_locator_value and ("://" in step.target_locator_value or " " not in step.target_locator_value.strip()):
                url = step.target_locator_value.strip()

        method = str(meta.get("method") or payload.get("method") or "GET").strip().upper()
        headers = meta.get("headers") if "headers" in meta else payload.get("headers")
        params = meta.get("params") if "params" in meta else payload.get("params")
        json_body = meta.get("json") if "json" in meta else payload.get("json")
        body = meta.get("body") if "body" in meta else payload.get("body")
        expected_status = meta.get("expected_status") if "expected_status" in meta else payload.get("expected_status")
        idempotency_key = meta.get("idempotency_key") or payload.get("idempotency_key")

        return {
            "url": url,
            "method": method,
            "headers": headers if headers is not None else {},
            "params": params if params is not None else {},
            "json": json_body,
            "body": body,
            "expected_status": expected_status,
            "idempotency_key": idempotency_key,
            "raw_input": raw_input,
            "json_parse_error": json_parse_error,
        }

    @staticmethod
    def _normalize_ip_literal(hostname: str) -> Optional[ipaddress._BaseAddress]:
        """
        Parses standard IPv4/IPv6, unwraps IPv4-mapped IPv6 (e.g. ::ffff:169.254.169.254),
        and normalizes non-canonical IPv4 forms (decimal, hex 0x7f000001, octal, shorthand).
        """
        try:
            ip = ipaddress.ip_address(hostname)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                return ip.ipv4_mapped
            return ip
        except ValueError:
            pass

        # Reject/resolve obfuscated single-integer, hex, or octal IPv4 literals via inet_aton
        try:
            packed = socket.inet_aton(hostname)
            return ipaddress.ip_address(packed)
        except OSError:
            return None

    @classmethod
    def is_url_allowed(cls, url: str, allowed_domains: List[str], demo_mode: bool = False, allow_local_schemes: bool = True) -> bool:
        if not url or not str(url).strip():
            return False
        try:
            parsed = urlparse(str(url).strip())
            scheme = (parsed.scheme or "").lower()
            if scheme in ["file", "chrome"]:
                return allow_local_schemes
            if scheme not in ["http", "https"]:
                return False
            if parsed.username or parsed.password:
                return False
            hostname = parsed.hostname or ""
            if not hostname:
                return False

            allowed_clean = [d.lower().strip() for d in (allowed_domains or []) if d]

            ip = cls._normalize_ip_literal(hostname)
            if ip is not None:
                if ip.is_unspecified:
                    return False
                if ip.is_loopback:
                    return demo_mode or (str(ip) in allowed_clean or hostname.lower() in allowed_clean)
                if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                    return False
                for net in DISALLOWED_IP_NETWORKS:
                    if isinstance(ip, ipaddress.IPv4Address) and net.version == 4 and ip in net:
                        return False
                    if isinstance(ip, ipaddress.IPv6Address) and net.version == 6 and ip in net:
                        return False
            else:
                if hostname.lower() == "localhost":
                    return demo_mode or ("localhost" in allowed_clean)

            if "*" in allowed_clean:
                return True

            if hostname.lower() in allowed_clean:
                return True

            for d in allowed_clean:
                if hostname.lower().endswith("." + d):
                    return True

            return False
        except Exception:
            return False

    @staticmethod
    def contains_prompt_injection(text: Optional[str]) -> bool:
        if not text:
            return False
        for pat in SUSPICIOUS_PROMPT_INJECTION_PATTERNS:
            if pat.search(text):
                return True
        return False

    @classmethod
    def _validate_api_operation(
        cls,
        step: ActionStep,
        allowed_domains: List[str],
        demo_mode: bool,
        checks: List[GuardrailCheckItem],
    ) -> Optional[ValidationResult]:
        from app.adapters.router import ExecutionRouter
        from app.adapters.github_adapter import GitHubAPIAdapter

        spec = cls.parse_api_step_spec(step)
        if spec["json_parse_error"]:
            checks.append(GuardrailCheckItem(
                check_name="api_payload_syntax",
                passed=False,
                message=spec["json_parse_error"],
                details={},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=spec["json_parse_error"],
                checks=checks,
            )

        method = spec["method"]
        if method not in ALLOWED_HTTP_METHODS:
            reason = f"Unsupported HTTP method '{method}'. Allowed methods: {sorted(ALLOWED_HTTP_METHODS)}."
            checks.append(GuardrailCheckItem(
                check_name="api_http_method",
                passed=False,
                message=reason,
                details={"method": method},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=reason,
                checks=checks,
            )
        checks.append(GuardrailCheckItem(
            check_name="api_http_method",
            passed=True,
            message=f"HTTP method '{method}' is permitted.",
            details={"method": method},
        ))

        # Validate headers & params structure and CRLF injection
        headers = spec["headers"]
        if not isinstance(headers, dict):
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason="API headers must be a JSON object/dictionary.",
                checks=checks,
            )
        for hk, hv in headers.items():
            if any(c in str(hk) or c in str(hv) for c in ("\r", "\n")):
                return ValidationResult(
                    verdict="rejected",
                    can_proceed=False,
                    rejection_reason="API headers contain illegal newline characters.",
                    checks=checks,
                )

        params = spec["params"]
        if not isinstance(params, dict):
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason="API query parameters must be a JSON object/dictionary.",
                checks=checks,
            )

        # Prompt injection checks on string body/params
        for text_candidate in (
            str(spec["json"]) if spec["json"] is not None else "",
            str(spec["body"]) if spec["body"] is not None else "",
            str(params) if params else "",
        ):
            if cls.contains_prompt_injection(text_candidate):
                return ValidationResult(
                    verdict="rejected",
                    can_proceed=False,
                    rejection_reason="API request payload rejected: detected untrusted override pattern.",
                    checks=checks,
                )

        target_url = spec["url"]
        if not target_url:
            # Check if this is a recognized natural-language GitHub API shortcut
            gh_match = ExecutionRouter.can_route_to_github_api(step.input_value or step.intent)
            if not gh_match:
                return ValidationResult(
                    verdict="rejected",
                    can_proceed=False,
                    rejection_reason="api_operation step is missing a valid HTTP/HTTPS URL or supported API intent.",
                    checks=checks,
                    url_allowed=False,
                )
            op_type, owner, repo = gh_match
            base = GitHubAPIAdapter.BASE_URL.rstrip("/")
            target_url = f"{base}/repos/{owner}/{repo}" + ("/releases" if op_type == "get_releases" else "")

        safe_target_url = cls.redact_url(target_url)
        parsed = urlparse(target_url)
        if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
            reason = f"Invalid API target URL '{safe_target_url}'. Must be an absolute http:// or https:// URL."
            checks.append(GuardrailCheckItem(
                check_name="api_url_validity",
                passed=False,
                message=reason,
                details={"url": safe_target_url},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=reason,
                checks=checks,
                url_allowed=False,
            )

        url_ok = cls.is_url_allowed(target_url, allowed_domains, demo_mode=demo_mode, allow_local_schemes=False)
        checks.append(GuardrailCheckItem(
            check_name="url_destination_allowlist",
            passed=url_ok,
            message=f"API URL '{safe_target_url}' allowed under active domain policy: {url_ok}",
            details={"url": safe_target_url, "allowed_domains": allowed_domains},
        ))
        if not url_ok:
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"API target '{safe_target_url}' violates domain allowlist or SSRF private-network policy.",
                checks=checks,
                url_allowed=False,
            )

        return None

    @classmethod
    async def validate_action(
        cls,
        step: ActionStep,
        page: Optional[Page],
        allowed_domains: List[str],
        demo_mode: bool = False,
        approval_granted: bool = False,
        require_approval_for_high_risk: bool = True,
    ) -> ValidationResult:
        checks: List[GuardrailCheckItem] = []

        # 1. URL Domain & SSRF check for navigation
        if step.action_type == "navigate":
            target_url = step.input_value or ""
            safe_nav_url = cls.redact_url(target_url)
            url_ok = cls.is_url_allowed(target_url, allowed_domains, demo_mode=demo_mode)
            checks.append(GuardrailCheckItem(
                check_name="url_destination_allowlist",
                passed=url_ok,
                message=f"URL '{safe_nav_url}' allowed under active domain policy: {url_ok}",
                details={"url": safe_nav_url, "allowed_domains": allowed_domains},
            ))
            if not url_ok:
                return ValidationResult(
                    verdict="rejected",
                    can_proceed=False,
                    rejection_reason=f"Navigation destination '{safe_nav_url}' violates domain allowlist or private network policy.",
                    checks=checks,
                    url_allowed=False,
                )

        # 2. Risk & Approval check
        if step.risk_classification in ["high", "critical"] and require_approval_for_high_risk:
            if not approval_granted:
                checks.append(GuardrailCheckItem(
                    check_name="human_approval_gate",
                    passed=False,
                    message=f"Action '{step.action_type}' has {step.risk_classification} risk classification and requires human authorization.",
                    details={"risk": step.risk_classification},
                ))
                return ValidationResult(
                    verdict="requires_approval",
                    can_proceed=False,
                    requires_approval=True,
                    rejection_reason=f"Action '{step.intent}' classified as {step.risk_classification} risk. Pausing for operator sign-off.",
                    checks=checks,
                )
            checks.append(GuardrailCheckItem(
                check_name="human_approval_gate",
                passed=True,
                message="Operator approval verified for high-impact action.",
                details={"risk": step.risk_classification},
            ))

        # 3. Prompt injection detection in input values
        if cls.contains_prompt_injection(step.input_value):
            checks.append(GuardrailCheckItem(
                check_name="prompt_injection_sanitization",
                passed=False,
                message="Potential prompt injection or untrusted override pattern detected in action parameter.",
                details={"input": cls.redact_text_secrets(step.input_value)},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason="Action rejected: Detected untrusted system override pattern in payload.",
                checks=checks,
            )

        # 3B. API Operation validation (URL, SSRF, HTTP method, headers, payload)
        if step.action_type == "api_operation":
            api_failure = cls._validate_api_operation(step, allowed_domains, demo_mode, checks)
            if api_failure is not None:
                return api_failure
            return ValidationResult(
                verdict="passed",
                can_proceed=True,
                checks=checks,
                url_allowed=True,
            )

        # System command safety validation
        if step.action_type == "system_command":
            cmd = (step.input_value or "").lower()
            dangerous_patterns = [r"\bformat\b", r"\bdel\s+/[sfq]", r"\brmdir\s+/[sfq]", r"\bdrop\s+database\b", r"\breg\s+delete\b"]
            for dp in dangerous_patterns:
                if re.search(dp, cmd):
                    checks.append(GuardrailCheckItem(
                        check_name="system_command_safety",
                        passed=False,
                        message=f"Dangerous command pattern detected and rejected: {cmd}",
                        details={"cmd": cmd},
                    ))
                    return ValidationResult(
                        verdict="rejected",
                        can_proceed=False,
                        rejection_reason=f"Safety Gate rejected dangerous OS command payload: {cmd}",
                        checks=checks,
                    )

        # Actions that do not require DOM element targeting
        if step.action_type in [
            "navigate", "wait_for_condition",
            "request_approval", "request_clarification", "launch_app", "system_command",
        ]:
            return ValidationResult(
                verdict="passed",
                can_proceed=True,
                checks=checks,
                url_allowed=True,
            )

        # 4. Target element existence, uniqueness, visibility, and enabled state
        selector = step.target_locator_value
        if not selector:
            checks.append(GuardrailCheckItem(
                check_name="target_locator_specified",
                passed=False,
                message="Step does not provide a target locator.",
                details={},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"Step '{step.step_id}' missing target locator value.",
                checks=checks,
            )

        if not page:
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason="No active browser page session available for interaction.",
                checks=checks,
            )

        count = 0
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count == 0:
                try:
                    wait_time = min(step.timeout_ms or 5000, 5000)
                    await page.wait_for_selector(selector, timeout=wait_time, state="attached")
                    count = await locator.count()
                except Exception:
                    pass
        except Exception as e:
            checks.append(GuardrailCheckItem(
                check_name="target_locator_validity",
                passed=False,
                message=f"Locator syntax invalid or query threw error: {str(e)}",
                details={"selector": selector},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"Invalid selector query '{selector}': {str(e)}",
                checks=checks,
            )

        # Existence check
        if count == 0:
            checks.append(GuardrailCheckItem(
                check_name="target_element_existence",
                passed=False,
                message=f"Target element matching '{selector}' was not found in current DOM.",
                details={"selector": selector, "count": 0},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"Target element '{selector}' does not exist on the current page.",
                checks=checks,
                target_uniqueness_count=0,
                target_visible=False,
                requires_replanning=True,
            )

        # Uniqueness check: reject ambiguous multi-match selectors for unique-target actions
        allow_first_visible = bool((step.metadata or {}).get("allow_first_visible"))
        target_el = locator.first
        if count > 1:
            if step.action_type in UNIQUE_TARGET_ACTIONS and not allow_first_visible:
                visible_matches = 0
                for idx in range(min(count, 10)):
                    try:
                        cand = locator.nth(idx)
                        if await cand.is_visible():
                            visible_matches += 1
                            if visible_matches == 1:
                                target_el = cand
                    except Exception:
                        pass

                # Reject whenever selector matches >1 elements (or >1 visible elements) without explicit disambiguation
                if visible_matches != 1 or count > 1:
                    checks.append(GuardrailCheckItem(
                        check_name="target_element_uniqueness",
                        passed=False,
                        message=f"Ambiguous selector '{selector}' matched {count} elements ({visible_matches} visible). Unique 1/1 target required.",
                        details={"selector": selector, "count": count, "visible_count": visible_matches},
                    ))
                    return ValidationResult(
                        verdict="rejected",
                        can_proceed=False,
                        rejection_reason=(
                            f"Ambiguous selector '{selector}' matched {count} elements ({visible_matches} visible). "
                            "Explicit disambiguation or a unique 1/1 locator is required."
                        ),
                        checks=checks,
                        target_uniqueness_count=count,
                        target_visible=visible_matches > 0,
                        requires_replanning=True,
                        ambiguity_detected=True,
                    )

            checks.append(GuardrailCheckItem(
                check_name="target_element_uniqueness",
                passed=True,
                message=f"Selector '{selector}' matched {count} elements (allowed for '{step.action_type}').",
                details={"selector": selector, "count": count},
            ))
            for idx in range(min(count, 5)):
                try:
                    cand = locator.nth(idx)
                    if await cand.is_visible():
                        target_el = cand
                        break
                except Exception:
                    pass
        else:
            checks.append(GuardrailCheckItem(
                check_name="target_element_uniqueness",
                passed=True,
                message=f"Selector '{selector}' matched uniquely (1/1).",
                details={"selector": selector, "count": 1},
            ))

        # Visibility and Enabled check
        if selector in ["body", "html"] or step.action_type == "read_text":
            is_visible = True
            is_enabled = True
        else:
            is_visible = await target_el.is_visible()
            if not is_visible:
                try:
                    await target_el.scroll_into_view_if_needed(timeout=800)
                    is_visible = await target_el.is_visible()
                except Exception:
                    pass
            is_enabled = await target_el.is_enabled()

        if not is_visible:
            checks.append(GuardrailCheckItem(
                check_name="target_element_visibility",
                passed=False,
                message="Target element exists in DOM but is not currently visible or rendered.",
                details={"selector": selector},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"Element '{selector}' is hidden or off-screen.",
                checks=checks,
                target_visible=False,
                target_enabled=is_enabled,
                target_uniqueness_count=count,
            )

        if not is_enabled and step.action_type in ["click", "fill", "select_option"]:
            checks.append(GuardrailCheckItem(
                check_name="target_element_enabled",
                passed=False,
                message="Target element is disabled in the current DOM state.",
                details={"selector": selector},
            ))
            return ValidationResult(
                verdict="rejected",
                can_proceed=False,
                rejection_reason=f"Element '{selector}' is currently disabled.",
                checks=checks,
                target_visible=is_visible,
                target_enabled=False,
                target_uniqueness_count=count,
            )

        checks.append(GuardrailCheckItem(
            check_name="pre_execution_guardrails_passed",
            passed=True,
            message=f"Target element validated: unique (1/{count}), visible, enabled, and compatible with '{step.action_type}'.",
            details={"selector": selector, "count": count},
        ))

        return ValidationResult(
            verdict="passed",
            can_proceed=True,
            checks=checks,
            target_uniqueness_count=count,
            target_visible=True,
            target_enabled=True,
            url_allowed=True,
        )
