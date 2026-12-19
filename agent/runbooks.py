"""Runbook catalog and deterministic matcher for incident response."""

import json
from typing import Any

RUNBOOKS: list[dict[str, Any]] = [
    {
        "id": "rb-crashloop-restart",
        "title": "Pod crash loop or repeated restarts",
        "risk": "medium",
        "services": ["backend", "frontend", "database-stub"],
        "signals": [
            "crashloopbackoff",
            "oomkill",
            "oomkilled",
            "back-off",
            "restart",
            "liveness probe",
            "pod delete",
            "pod-delete",
            "litmuschaos",
        ],
        "steps": [
            "Check pod events and previous container logs.",
            "Restart the failing pod or deployment rollout.",
            "Confirm the replacement pod becomes Ready.",
        ],
        "verification_steps": [
            "Pod phase is Running and all containers are Ready.",
            "Restart count stops increasing for 5 minutes.",
        ],
        "rollback_steps": [
            "Roll back the deployment if restarts continue after restart.",
        ],
    },
    {
        "id": "rb-deploy-rollback",
        "title": "Recent deployment regression",
        "risk": "high",
        "services": ["backend", "frontend", "database-stub"],
        "signals": [
            "rollback",
            "deploy",
            "deployment",
            "commit",
            "release",
            "bad build",
            "configuration",
            "configmap",
        ],
        "steps": [
            "Confirm the suspect commit timestamp matches the incident start.",
            "Request operator approval for rollback.",
            "Roll back to the previous healthy revision.",
        ],
        "verification_steps": [
            "Rollout status reports the desired replicas are ready.",
            "Error rate and latency return to baseline.",
        ],
        "rollback_steps": [
            "Re-apply the new revision after a fix is verified.",
        ],
    },
    {
        "id": "rb-resource-saturation",
        "title": "CPU or memory saturation",
        "risk": "low",
        "services": ["backend", "frontend", "database-stub"],
        "signals": [
            "cpu",
            "memory",
            "saturation",
            "high load",
            "event loop blocked",
            "throttle",
            "resource exhaustion",
        ],
        "steps": [
            "Identify the saturated service and pod.",
            "Scale replicas within the policy replica limit.",
            "Watch CPU and memory headroom until stable.",
        ],
        "verification_steps": [
            "CPU usage stays below 80 percent.",
            "Memory usage stays below 85 percent.",
        ],
        "rollback_steps": [
            "Scale back to the previous replica count if latency regresses.",
        ],
    },
    {
        "id": "rb-database-connections",
        "title": "Database connection pool or query timeout",
        "risk": "medium",
        "services": ["backend", "database-stub"],
        "signals": [
            "database",
            "database-stub",
            "connection pool",
            "connection timed out",
            "psycopg2",
            "sqlalchemy",
            "deadlock",
            "query",
        ],
        "steps": [
            "Check database pod health and connection saturation.",
            "Restart the backend pod to clear the exhausted pool.",
            "Scale backend replicas if the pool pressure is shared.",
        ],
        "verification_steps": [
            "Database errors stop appearing in backend logs.",
            "Request error rate returns below 1 percent.",
        ],
        "rollback_steps": [
            "Restore the previous pool configuration if errors increase.",
        ],
    },
    {
        "id": "rb-disk-pressure",
        "title": "Disk pressure or write failure",
        "risk": "high",
        "services": ["database-stub", "backend"],
        "signals": [
            "disk",
            "no space left",
            "write-ahead",
            "disk full",
            "disk-fill",
            "storage",
        ],
        "steps": [
            "Find the pod and volume causing disk pressure.",
            "Free space or expand the volume before restarting.",
            "Restart the pod after free space is available.",
        ],
        "verification_steps": [
            "Writes succeed and no disk-full errors appear in logs.",
            "Pod stays Running without eviction events.",
        ],
        "rollback_steps": [
            "Restore deleted data from backup if cleanup removed data.",
        ],
    },
    {
        "id": "rb-network-latency",
        "title": "Network latency or gateway timeout",
        "risk": "medium",
        "services": ["frontend", "backend", "database-stub"],
        "signals": [
            "latency",
            "network",
            "gateway timeout",
            "504",
            "timeout",
            "dns",
            "packet loss",
            "network-latency",
        ],
        "steps": [
            "Check dependency latency between frontend, backend, and database.",
            "Confirm no recent deployment changed network settings.",
            "Restart the bottleneck service if latency is stuck.",
        ],
        "verification_steps": [
            "P95 latency returns under the SLO threshold.",
            "Gateway timeout responses stop.",
        ],
        "rollback_steps": [
            "Roll back recent network configuration changes.",
        ],
    },
]


def list_runbooks() -> list[dict[str, Any]]:
    """Return all runbooks in a stable order."""
    return [dict(runbook) for runbook in RUNBOOKS]


def get_runbook(runbook_id: str) -> dict[str, Any] | None:
    """Return one runbook by id, or None."""
    for runbook in RUNBOOKS:
        if runbook["id"] == runbook_id:
            return dict(runbook)
    return None


def _flatten_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.lower()
    try:
        return json.dumps(value, default=str).lower()
    except Exception:
        return str(value).lower()


def match_runbook(
    service: str,
    metric_snapshot: dict[str, float] | None,
    findings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pick the best runbook from alert and diagnostic evidence."""
    parts = [str(service)]
    snapshot = metric_snapshot or {}
    if snapshot:
        parts.append(_flatten_text(snapshot))
        cpu = float(snapshot.get("cpu_usage", snapshot.get("cpu", 0.0)) or 0.0)
        memory = float(snapshot.get("memory_usage", snapshot.get("memory", 0.0)) or 0.0)
        if cpu > 1.0:
            cpu = cpu / 100.0
        if memory > 1.0:
            memory = memory / 100.0
        if cpu >= 0.85:
            parts.append("cpu saturation high load")
        if memory >= 0.85:
            parts.append("memory saturation resource exhaustion")
        if float(snapshot.get("pod_restarts", 0.0) or 0.0) > 0:
            parts.append("pod restart crashloopbackoff")
    if findings:
        parts.append(_flatten_text(findings))
    haystack = " ".join(parts)

    best: dict[str, Any] | None = None
    best_score = 0
    best_signals: list[str] = []
    for runbook in RUNBOOKS:
        matched = [signal for signal in runbook["signals"] if signal in haystack]
        service_bonus = 1 if service in runbook["services"] else 0
        score = len(matched) * 2 + service_bonus
        if score > best_score:
            best = runbook
            best_score = score
            best_signals = matched

    if best is None or best_score <= 1:
        return {
            "runbook_id": "rb-generic-triage",
            "title": "Generic incident triage",
            "risk": "medium",
            "confidence": 0.4,
            "matched_signals": [],
            "steps": [
                "Review the alert snapshot and recent cluster events.",
                "Inspect logs for the affected service.",
                "Escalate to a human SRE if the cause is unclear.",
            ],
            "verification_steps": [
                "Alert clears and golden signals return to baseline.",
            ],
            "rollback_steps": [
                "Undo the last remediation change if signals worsen.",
            ],
        }

    confidence = min(0.95, 0.45 + 0.07 * len(best_signals) + (0.05 if service in best["services"] else 0.0))
    return {
        "runbook_id": best["id"],
        "title": best["title"],
        "risk": best["risk"],
        "confidence": round(confidence, 2),
        "matched_signals": best_signals,
        "steps": list(best["steps"]),
        "verification_steps": list(best["verification_steps"]),
        "rollback_steps": list(best["rollback_steps"]),
    }
