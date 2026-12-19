"""Server-side remediation policy. Client flags cannot bypass these decisions."""

import os
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger()

SAFE_AUTONOMOUS_ACTIONS = ("restart", "scale")
DEFAULT_PROTECTED_NAMESPACES = ("kube-system", "kube-public", "kube-node-lease")


@dataclass(frozen=True)
class PolicyDecision:
    decision: str  # "allow", "require_approval", or "deny"
    reason: str
    constraints: dict[str, Any] = field(default_factory=dict)


def _normalize_action(action: str) -> str:
    return action.strip().lower()


def _env_csv(name: str, default: tuple[str, ...] = ()) -> set[str]:
    raw = os.getenv(name)
    if raw is None:
        return {item.lower() for item in default}
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def get_protected_namespaces() -> set[str]:
    return _env_csv("REMEDIATION_PROTECTED_NAMESPACES", DEFAULT_PROTECTED_NAMESPACES)


def get_denied_actions() -> set[str]:
    return _env_csv("REMEDIATION_DENIED_ACTIONS")


def get_max_replicas() -> int:
    raw = os.getenv("REMEDIATION_MAX_REPLICAS", "20")
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("Invalid REMEDIATION_MAX_REPLICAS value, using default", value=raw)
        return 20


def get_autonomous_confidence_threshold() -> float:
    raw = os.getenv("AUTONOMOUS_CONFIDENCE_THRESHOLD", "0.65")
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "Invalid AUTONOMOUS_CONFIDENCE_THRESHOLD value, using default", value=raw
        )
        return 0.65


def evaluate_policy(request: Any) -> PolicyDecision:
    """Evaluate one remediation request against the server policy."""
    action_type = _normalize_action(request.recommended_action)
    namespace = (getattr(request, "namespace", None) or "neuroops-demo").strip()

    if action_type in get_denied_actions():
        return PolicyDecision(
            decision="deny",
            reason=f"Action '{action_type}' is disabled by server policy.",
            constraints={"denied_actions": sorted(get_denied_actions())},
        )

    protected = get_protected_namespaces()
    if namespace in protected:
        return PolicyDecision(
            decision="deny",
            reason=f"Namespace '{namespace}' is protected by server policy.",
            constraints={"protected_namespaces": sorted(protected)},
        )

    if "scale" in action_type:
        replicas = getattr(request, "replicas", None)
        max_replicas = get_max_replicas()
        if replicas is not None and (replicas < 0 or replicas > max_replicas):
            return PolicyDecision(
                decision="deny",
                reason=(
                    f"Requested replicas {replicas} is outside the allowed range "
                    f"0..{max_replicas}."
                ),
                constraints={"max_replicas": max_replicas},
            )

    if action_type == "none":
        return PolicyDecision(decision="allow", reason="No remediation action proposed.")

    if getattr(request, "requires_human_approval", False):
        return PolicyDecision(
            decision="require_approval",
            reason="Caller marked this action for human approval.",
        )

    if not any(safe_action in action_type for safe_action in SAFE_AUTONOMOUS_ACTIONS):
        return PolicyDecision(
            decision="require_approval",
            reason=f"Action '{action_type}' is not on the autonomous allow list.",
        )

    threshold = get_autonomous_confidence_threshold()
    confidence = float(getattr(request, "confidence", 0.0) or 0.0)
    if confidence < threshold:
        return PolicyDecision(
            decision="require_approval",
            reason=(
                f"Confidence {confidence:.2f} is below the autonomous threshold "
                f"{threshold:.2f}."
            ),
            constraints={"confidence_threshold": threshold},
        )

    return PolicyDecision(
        decision="allow",
        reason="Safe action with sufficient confidence.",
    )


def get_policy_snapshot() -> dict[str, Any]:
    """Return the effective policy for operators and audit records."""
    return {
        "autonomous_actions": list(SAFE_AUTONOMOUS_ACTIONS),
        "confidence_threshold": get_autonomous_confidence_threshold(),
        "protected_namespaces": sorted(get_protected_namespaces()),
        "denied_actions": sorted(get_denied_actions()),
        "max_replicas": get_max_replicas(),
    }
