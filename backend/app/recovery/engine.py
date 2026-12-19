import random
import re
from typing import Dict, Any, Optional, Literal, Tuple, List, Set
from app.models.actions import ActionStep
from app.models.inspector import PageObservation, ElementObservation

FailureClass = Literal[
    "transient_network",
    "element_not_ready",
    "stale_context",
    "selector_not_found",
    "ambiguous_selector",
    "permission_denied",
    "non_idempotent_risk",
    "fatal",
]

_STOP_WORDS: Set[str] = {
    "the", "a", "an", "to", "for", "of", "on", "in", "at", "by", "and", "or",
    "with", "from", "click", "press", "tap", "fill", "type", "enter", "select",
    "choose", "button", "btn", "link", "input", "field", "element", "old", "new",
    "target", "item", "page", "step",
}

_NON_IDEMPOTENT_KEYWORDS = (
    "submit", "pay", "payment", "purchase", "buy", "checkout", "delete",
    "remove", "destroy", "transfer", "confirm", "order", "approve", "charge",
)


class RecoveryEngine:
    """
    Classifies execution failures, enforces bounded retries with exponential
    backoff and jitter, safeguards non-idempotent operations, resolves stale
    locators via DOM reinspection, and coordinates replanning.
    """

    NON_IDEMPOTENT_ACTIONS = ["click", "submit"]
    RETRYABLE_HTTP_STATUSES = {408, 429, 502, 503, 504}
    PERMISSION_HTTP_STATUSES = {401, 403}
    PERMANENT_CLIENT_HTTP_STATUSES = {400, 404, 405, 410, 422}

    @classmethod
    def classify_failure(
        cls,
        step: ActionStep,
        error_msg: str,
        status_code: Optional[int] = None,
        failure_hint: Optional[str] = None,
        ambiguity_detected: bool = False,
    ) -> FailureClass:
        if ambiguity_detected:
            return "ambiguous_selector"

        if status_code is not None:
            if status_code in cls.RETRYABLE_HTTP_STATUSES:
                return "transient_network"
            if status_code in cls.PERMISSION_HTTP_STATUSES:
                return "permission_denied"
            if status_code in cls.PERMANENT_CLIENT_HTTP_STATUSES or (400 <= status_code < 500):
                return "fatal"
            if status_code >= 500:
                return "transient_network"

        if failure_hint in (
            "transient_network",
            "element_not_ready",
            "stale_context",
            "selector_not_found",
            "ambiguous_selector",
            "permission_denied",
            "non_idempotent_risk",
            "fatal",
        ):
            return failure_hint  # type: ignore[return-value]

        msg = (error_msg or "").lower()
        if any(k in msg for k in ("ambiguous", "multiple elements", "matched multiple", "uniqueness failure")):
            return "ambiguous_selector"
        if any(k in msg for k in ("captcha", "anti-bot", "allowlist", "permission", "private network", "ssrf", "unauthorized", "forbidden", "override pattern", "dangerous os command", "unsupported http method")):
            return "permission_denied"
        if any(k in msg for k in ("stale", "execution context was destroyed", "detached", "frame was detached")):
            return "stale_context"
        if any(k in msg for k in ("net::err", "econnrefused", "econnreset", "connection refused", "connection error", "network error", "429", "502", "503", "504", "rate limit", "service unavailable")):
            return "transient_network"
        if any(k in msg for k in ("timeout", "timed out", "waiting for selector", "not visible", "not enabled", "disabled")):
            return "element_not_ready"
        if any(k in msg for k in ("not found", "missing", "does not exist")):
            return "selector_not_found"
        return "fatal"

    @classmethod
    def is_idempotent_step(cls, step: ActionStep, method: Optional[str] = None) -> Tuple[bool, str]:
        meta = step.metadata or {}
        if meta.get("idempotent") is True or bool(meta.get("idempotency_key")):
            return True, "Step explicitly marked idempotent or carries an idempotency key."

        if step.action_type == "api_operation":
            http_method = (method or meta.get("method") or "GET").strip().upper()
            if http_method in ("GET", "HEAD", "OPTIONS"):
                return True, f"HTTP {http_method} is safe and idempotent."
            return False, f"Non-idempotent HTTP {http_method} request cannot be automatically retried without an idempotency key."

        if step.risk_classification in ["high", "critical"] and step.action_type in cls.NON_IDEMPOTENT_ACTIONS + ["fill", "select_option"]:
            return False, "Non-idempotent high-impact action cannot be automatically retried without state re-verification."

        if step.action_type in ("click", "submit"):
            combined = f"{step.intent} {step.target_description or ''} {step.target_locator_value or ''}".lower()
            if any(kw in combined for kw in _NON_IDEMPOTENT_KEYWORDS):
                return False, "Potentially non-idempotent UI mutation action cannot be blindly retried."

        return True, "Action is safe for bounded retry."

    @classmethod
    def is_safe_to_retry(
        cls,
        step: ActionStep,
        current_retries: int,
        failure_class: FailureClass,
        method: Optional[str] = None,
        outcome_uncertain: bool = False,
    ) -> Tuple[bool, str]:
        max_retries = max(0, min(int(step.retry_policy), 5))
        if current_retries >= max_retries:
            return False, f"Maximum bounded retries ({max_retries}) exhausted for step {step.step_id}."

        if failure_class in ("fatal", "permission_denied", "non_idempotent_risk", "ambiguous_selector", "selector_not_found"):
            return False, f"Failure class '{failure_class}' is non-recoverable via blind retry."

        idempotent, idem_reason = cls.is_idempotent_step(step, method=method)
        if not idempotent:
            return False, idem_reason

        if outcome_uncertain and not idempotent:
            return False, "Outcome of non-idempotent operation is uncertain; refusing duplicate execution."

        if failure_class in ("element_not_ready", "transient_network", "stale_context"):
            return True, f"Failure classified as '{failure_class}'. Bounded retry permitted ({current_retries + 1}/{max_retries})."

        return False, "Retry denied by safety policy."

    @staticmethod
    def compute_backoff_seconds(
        attempt: int,
        retry_after: Optional[float] = None,
        base: float = 0.25,
        max_backoff: float = 5.0,
    ) -> float:
        if retry_after is not None and retry_after > 0:
            return min(float(retry_after), 30.0)
        exp_delay = min(max_backoff, base * (2 ** max(0, attempt)))
        jitter = random.uniform(0.0, 0.1)
        return round(exp_delay + jitter, 3)

    @staticmethod
    def _extract_tokens(text: Optional[str]) -> Set[str]:
        if not text:
            return set()
        # Strip CSS punctuation and split camelCase / snake_case / kebab-case
        spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
        raw_parts = re.findall(r"[a-z0-9]+", spaced.lower())
        tokens: Set[str] = set()
        for part in raw_parts:
            # Normalize version suffixes like v1, v2, 01 when part is purely version/numeric
            if re.fullmatch(r"v\d+|\d+", part):
                continue
            if len(part) >= 2 and part not in _STOP_WORDS:
                tokens.add(part)
        return tokens

    @classmethod
    def _is_action_compatible(cls, step: ActionStep, el: ElementObservation) -> bool:
        if not el.is_visible or not el.is_enabled or el.uniqueness_count != 1:
            return False
        tag = (el.tag_name or "").lower()
        role = (el.role or "").lower()
        input_type = (el.input_type or "").lower()

        if step.action_type in ("click", "download_file"):
            return (
                tag in ("button", "a")
                or role in ("button", "link", "checkbox", "menuitem", "tab")
                or (tag == "input" and input_type in ("submit", "button", "checkbox", "radio"))
            )
        if step.action_type == "fill":
            return el.is_editable or tag in ("input", "textarea")
        if step.action_type == "select_option":
            return tag == "select"
        return True

    @classmethod
    def resolve_stale_locator(cls, step: ActionStep, page_obs: Optional[PageObservation]) -> Dict[str, Any]:
        """
        Inspects live DOM observations to determine whether a missing/stale target
        element still exists unambiguously under a refreshed locator.
        """
        if not page_obs or not page_obs.interactive_elements:
            return {
                "resolved": False,
                "new_locator": None,
                "ambiguous": False,
                "candidates": [],
                "reason": "No interactive DOM elements available for stale-locator resolution.",
            }

        query_tokens = (
            cls._extract_tokens(step.target_locator_value)
            | cls._extract_tokens(step.target_description)
            | cls._extract_tokens(step.intent)
        )
        if not query_tokens:
            return {
                "resolved": False,
                "new_locator": None,
                "ambiguous": False,
                "candidates": [],
                "reason": "Insufficient semantic tokens in failed step to match a refreshed locator.",
            }

        scored: List[Tuple[float, ElementObservation]] = []
        for el in page_obs.interactive_elements:
            if not cls._is_action_compatible(step, el):
                continue

            el_id_tokens = cls._extract_tokens(el.attributes.get("id")) | cls._extract_tokens(el.attributes.get("name")) | cls._extract_tokens(el.attributes.get("data-testid"))
            el_text_tokens = cls._extract_tokens(el.text) | cls._extract_tokens(el.name) | cls._extract_tokens(el.placeholder) | cls._extract_tokens(el.selector)
            all_el_tokens = el_id_tokens | el_text_tokens
            if not all_el_tokens:
                continue

            id_overlap = len(query_tokens & el_id_tokens)
            text_overlap = len(query_tokens & el_text_tokens)
            total_overlap = len(query_tokens & all_el_tokens)
            if total_overlap == 0:
                continue

            # Weighted score favoring strong attribute/id alignment + text alignment
            score = (id_overlap * 2.0) + (text_overlap * 1.0)
            if step.target_locator_value and el.selector != step.target_locator_value:
                scored.append((score, el))
            elif step.target_locator_value is None:
                scored.append((score, el))

        if not scored:
            return {
                "resolved": False,
                "new_locator": None,
                "ambiguous": False,
                "candidates": [],
                "reason": "No action-compatible DOM candidate matched the original target semantics.",
            }

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top_score, top_el = scored[0]
        tied = [el for s, el in scored if s == top_score]

        if len(tied) > 1:
            return {
                "resolved": False,
                "new_locator": None,
                "ambiguous": True,
                "candidates": [c.selector for c in tied],
                "reason": f"Ambiguous recovery: {len(tied)} DOM elements matched equally ({[c.selector for c in tied]}).",
            }

        # Require at least one solid semantic match (score >= 1.0)
        if top_score < 1.0:
            return {
                "resolved": False,
                "new_locator": None,
                "ambiguous": False,
                "candidates": [top_el.selector],
                "reason": "Candidate match confidence too weak for safe deterministic locator refresh.",
            }

        return {
            "resolved": True,
            "new_locator": top_el.selector,
            "ambiguous": False,
            "candidates": [top_el.selector],
            "reason": f"Unambiguously matched refreshed locator '{top_el.selector}' via DOM reinspection (score={top_score:.1f}).",
        }
