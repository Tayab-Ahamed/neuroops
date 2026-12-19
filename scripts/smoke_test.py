"""Live smoke test for a running NeuroOps Docker Compose stack."""

import json
import os
import sys
import time
import urllib.error
import urllib.request

DETECTOR = os.getenv("DETECTOR_URL", "http://localhost:8001").rstrip("/")
AGENT = os.getenv("AGENT_URL", "http://localhost:8002").rstrip("/")
REMEDIATOR = os.getenv("REMEDIATOR_URL", "http://localhost:8003").rstrip("/")
API_KEY = os.getenv("NEUROOPS_API_KEY", "")


def request(method, url, payload=None, expect=200):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if API_KEY:
        headers["X-API-Key"] = API_KEY
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            status = response.status
            body = response.read().decode()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read().decode()
    if status != expect:
        raise AssertionError(f"{method} {url} returned {status}, expected {expect}: {body}")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def check(name, condition, detail=""):
    if not condition:
        raise AssertionError(f"FAILED {name}: {detail}")
    print(f"PASS {name}")


def main():
    # 1. Health checks
    for name, base in (("detector", DETECTOR), ("agent", AGENT), ("remediator", REMEDIATOR)):
        health = request("GET", f"{base}/health")
        check(f"{name} /health", health.get("status") == "ok", str(health))

    # 2. Detector endpoints
    alerts = request("GET", f"{DETECTOR}/alerts")
    check("detector /alerts", isinstance(alerts, list), str(alerts))
    predictive = request("GET", f"{DETECTOR}/alerts/predictive")
    check("detector /alerts/predictive", isinstance(predictive, list), str(predictive))
    correlated = request("GET", f"{DETECTOR}/alerts/correlated")
    check("detector /alerts/correlated", isinstance(correlated, list), str(correlated))
    detector_metrics = request("GET", f"{DETECTOR}/metrics")
    check("detector /metrics", "neuroops_" in str(detector_metrics))

    # 3. Agent investigation and new features
    alert = {
        "id": f"smoke-alert-{int(time.time())}",
        "service": "backend",
        "severity": "P1",
        "timestamp": time.time(),
        "metric_snapshot": {"cpu_usage": 92.0, "memory_usage": 88.0, "error_rate": 0.2},
        "anomaly_score": -0.9,
    }
    rca = request("POST", f"{AGENT}/investigate", alert)
    incident_id = rca["incident_id"]
    check("agent /investigate", bool(incident_id) and bool(rca["hypothesis"]), str(rca))

    incident = request("GET", f"{AGENT}/incidents/{incident_id}")
    check("agent /incidents/{id}", incident["incident_id"] == incident_id)
    trace = request("GET", f"{AGENT}/incidents/{incident_id}/trace")
    trace_agents = [step.get("agent") for step in trace]
    check(
        "agent trace has new agents",
        "capacity_planner" in trace_agents and "runbook_advisor" in trace_agents,
        str(trace_agents),
    )
    replay = request("POST", f"{AGENT}/incidents/{incident_id}/replay")
    check("agent replay", replay["status"] == "ok" and replay["step_count"] == len(trace))

    runbooks = request("GET", f"{AGENT}/runbooks")
    check("agent /runbooks", isinstance(runbooks, list) and len(runbooks) >= 6)
    runbook = request("GET", f"{AGENT}/runbooks/rb-crashloop-restart")
    check("agent /runbooks/{id}", runbook["id"] == "rb-crashloop-restart")

    feedback = request(
        "POST",
        f"{AGENT}/incidents/{incident_id}/feedback",
        {"diagnosis_correct": True, "actual_root_cause": "smoke test", "notes": "live"},
    )
    check("agent feedback", feedback["diagnosis_correct"] is True)
    feedback_stats = request("GET", f"{AGENT}/analytics/feedback")
    check("agent /analytics/feedback", feedback_stats["total_feedback"] >= 1)
    slo = request("GET", f"{AGENT}/analytics/slo")
    check("agent /analytics/slo", "error_budget_remaining_pct" in slo)
    report = request("GET", f"{AGENT}/incidents/{incident_id}/report")
    check("agent report markdown", f"# Incident Report: {incident_id}" in str(report))

    # 4. Remediator policy and health
    policy = request("GET", f"{REMEDIATOR}/policy")
    check("remediator /policy", "restart" in policy["autonomous_actions"])

    # 5. Approval + rollback flow
    incident_ref = f"smoke-rollback-{int(time.time())}"
    rollback_request = {
        "incident_id": incident_ref,
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.9,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Smoke test rollback approval flow",
        "deployment_name": "backend-deploy",
    }
    first = request("POST", f"{REMEDIATOR}/remediate", rollback_request)
    check(
        "remediator gates rollback before approval",
        first["success"] is False,
        str(first),
    )
    approvals = request("GET", f"{REMEDIATOR}/approvals")
    pending = [item for item in approvals if item["incident_id"] == incident_ref]
    check(
        "pending approval exists",
        len(pending) == 1 and pending[0]["status"] == "pending",
        str(pending),
    )

    decided = request(
        "POST",
        f"{REMEDIATOR}/approvals/{incident_ref}",
        {"decision": "approved", "source": "smoke"},
    )
    check("approval recorded", decided["status"] == "approved")

    retry = request("POST", f"{REMEDIATOR}/remediate", rollback_request)
    check(
        "approved rollback executes",
        retry["success"] is True
        and retry["metadata"]["approval_source"] == "smoke"
        and "Mock: Rolled back deployment" in retry["action_taken"],
        str(retry),
    )
    remaining = request("GET", f"{REMEDIATOR}/approvals")
    check(
        "approval consumed after execution",
        all(item["incident_id"] != incident_ref for item in remaining),
        str(remaining),
    )

    # A second retry must not execute the rollback again without a new approval.
    second = request("POST", f"{REMEDIATOR}/remediate", rollback_request)
    check(
        "approval cannot be reused",
        second["success"] is False,
        str(second),
    )

    # 6. Autonomous remediation path (rollout_restart)
    rollout = request(
        "POST",
        f"{REMEDIATOR}/remediate",
        {
            "incident_id": f"smoke-rollout-{int(time.time())}",
            "hypothesis": "CrashLoopBackOff on backend",
            "confidence": 0.9,
            "recommended_action": "rollout_restart",
            "requires_human_approval": False,
            "reasoning": "Smoke test rolling restart",
            "deployment_name": "backend-deploy",
        },
    )
    check(
        "autonomous rollout_restart executes",
        rollout["success"] is True and "Mock: Restarted deployment" in rollout["action_taken"],
        str(rollout),
    )

    actions = request("GET", f"{REMEDIATOR}/actions?limit=10")
    check("remediator /actions", isinstance(actions, list) and len(actions) >= 1)
    remediator_metrics = request("GET", f"{REMEDIATOR}/metrics")
    check("remediator /metrics", "neuroops_remediation" in str(remediator_metrics))

    print("ALL LIVE SMOKE CHECKS PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SMOKE TEST FAILED: {exc}")
        sys.exit(1)
