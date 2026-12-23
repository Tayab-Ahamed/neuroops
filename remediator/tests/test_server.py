import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from remediator.actions import ActionResult
from remediator.server import (
    actions_history,
    app,
    approval_records,
    flapping_history,
    limiter,
    remediation_store,
)
from remediator.store import RemediationStore

client = TestClient(app)


@pytest.fixture(autouse=True)
def clear_history():
    actions_history.clear()
    approval_records.clear()
    flapping_history.clear()
    remediation_store.clear()
    was_enabled = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was_enabled


def test_get_actions_empty():
    response = client.get("/actions")
    assert response.status_code == 200
    assert response.json() == []


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "actions_count" in data


def test_remediate_none_action():
    payload = {
        "incident_id": "inc-none",
        "hypothesis": "No anomaly detected, CPU usage within bounds",
        "confidence": 0.95,
        "recommended_action": "none",
        "requires_human_approval": False,
        "reasoning": "Golden signals look normal",
    }
    response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert "Escalated: No automated remediation executed" in data["action_taken"]

    # Check history contains action
    assert len(actions_history) == 1
    assert actions_history[0].success is True


def test_remediate_restart_p1_no_approval_with_alert_verification():
    payload = {
        "incident_id": "inc-restart",
        "hypothesis": "CrashLoopBackOff on service 'backend'",
        "confidence": 0.85,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "backend service is failing liveness probes",
        "alert": {
            "id": "alert-123",
            "service": "backend",
            "severity": "P1",
            "timestamp": 1234567.8,
            "metric_snapshot": {"cpu": 1.0},
            "anomaly_score": -0.8,
        },
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Successfully restarted backend pod", duration_seconds=1.2
    )

    # Mock K8s listing to resolve pod name, and verifier check
    mock_k8s_v1 = MagicMock()
    mock_pod = MagicMock()
    mock_pod.metadata.name = "backend-real-pod"
    mock_k8s_v1.list_namespaced_pod.return_value.items = [mock_pod]

    with (
        patch("remediator.server.restart_pod", return_value=mock_action_result) as mock_restart,
        patch("remediator.server.k8s_configured", True),
        patch("kubernetes.client.CoreV1Api", return_value=mock_k8s_v1),
        patch("remediator.server.verify_resolution", return_value=True) as mock_verify,
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["action_taken"] == "Successfully restarted backend pod"
        mock_restart.assert_called_with(namespace="neuroops-demo", pod_name="backend-real-pod")
        assert mock_verify.called


def test_remediate_restart_p1_no_pods_fallback():
    payload = {
        "incident_id": "inc-restart-fallback",
        "hypothesis": "CrashLoopBackOff on service 'frontend'",
        "confidence": 0.85,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "frontend service is crashing",
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Successfully restarted frontend pod", duration_seconds=1.2
    )

    # Mock K8s list returns empty list
    mock_k8s_v1 = MagicMock()
    mock_k8s_v1.list_namespaced_pod.return_value.items = []

    with (
        patch("remediator.server.restart_pod", return_value=mock_action_result) as mock_restart,
        patch("remediator.server.k8s_configured", True),
        patch("kubernetes.client.CoreV1Api", return_value=mock_k8s_v1),
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        mock_restart.assert_called_with(namespace="neuroops-demo", pod_name="frontend-pod-fallback")


def test_remediate_restart_p1_k8s_not_configured_fallback():
    payload = {
        "incident_id": "inc-restart-mock",
        "hypothesis": "CrashLoopBackOff on service 'database-stub'",
        "confidence": 0.85,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "database-stub service is crashing",
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Mock restarted pod", duration_seconds=0.5
    )

    with (
        patch("remediator.server.restart_pod", return_value=mock_action_result) as mock_restart,
        patch("remediator.server.k8s_configured", False),
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        mock_restart.assert_called_with(
            namespace="neuroops-demo", pod_name="database-stub-pod-mock"
        )


def test_remediate_restart_p1_pod_list_exception():
    payload = {
        "incident_id": "inc-restart-exc",
        "hypothesis": "CrashLoopBackOff on service 'backend'",
        "confidence": 0.85,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "backend is crashing",
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Successfully restarted backend pod", duration_seconds=1.2
    )

    # Mock K8s list raises exception
    mock_k8s_v1 = MagicMock()
    mock_k8s_v1.list_namespaced_pod.side_effect = Exception("Forbidden")

    with (
        patch("remediator.server.restart_pod", return_value=mock_action_result) as mock_restart,
        patch("remediator.server.k8s_configured", True),
        patch("kubernetes.client.CoreV1Api", return_value=mock_k8s_v1),
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        mock_restart.assert_called_with(namespace="neuroops-demo", pod_name="backend-pod-fallback")


def test_remediate_p2_human_approval_rejected():
    payload = {
        "incident_id": "inc-rollback-reject",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": True,
        "reasoning": "Suspect deployment found",
    }

    # Mock human rejection
    with patch("remediator.server.prompt_human", return_value=False) as mock_prompt:
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Rejected: Action 'rollback' rejected" in data["action_taken"]
        assert mock_prompt.called


def test_remediate_p2_human_approval_approved():
    payload = {
        "incident_id": "inc-rollback-approve",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": True,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Rolled back deployment", duration_seconds=3.5
    )

    with (
        patch("remediator.server.prompt_human", return_value=True) as mock_prompt,
        patch(
            "remediator.server.rollback_deployment", return_value=mock_action_result
        ) as mock_rollback,
    ):
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["action_taken"] == "Rolled back deployment"
        assert mock_prompt.called
        mock_rollback.assert_called_with(
            namespace="neuroops-demo", deployment_name="backend-deploy"
        )


def test_remediate_auto_approve_cannot_bypass_approval():
    payload = {
        "incident_id": "inc-rollback-auto-approve",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
        "auto_approve": True,
    }

    with (
        patch("remediator.server.prompt_human", return_value=False) as mock_prompt,
        patch("remediator.server.rollback_deployment") as mock_rollback,
    ):
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Rejected: Action 'rollback' rejected" in data["action_taken"]
        assert mock_prompt.called is True
        assert mock_rollback.called is False


def test_remediate_scale_deployment():
    payload = {
        "incident_id": "inc-scale",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.85,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 5,
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Scaled replicas to 5", duration_seconds=1.5
    )

    with patch("remediator.server.scale_deployment", return_value=mock_action_result) as mock_scale:
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["action_taken"] == "Scaled replicas to 5"
        mock_scale.assert_called_with(
            namespace="neuroops-demo", deployment_name="backend", replicas=5
        )


def test_remediate_patch_configmap():
    payload = {
        "incident_id": "inc-patch",
        "hypothesis": "Log level is DEBUG, causing IO bottlenecks on backend",
        "confidence": 0.75,
        "recommended_action": "patch_configmap",
        "requires_human_approval": False,
        "reasoning": "Set log level to INFO",
        "patch": {"data": {"LOG_LEVEL": "INFO"}},
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Patched ConfigMap", duration_seconds=0.6
    )

    with (
        patch("remediator.server.prompt_human", return_value=True),
        patch("remediator.server.patch_configmap", return_value=mock_action_result) as mock_patch,
    ):
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        mock_patch.assert_called_with(
            namespace="neuroops-demo", name="backend-config", patch={"data": {"LOG_LEVEL": "INFO"}}
        )


def test_remediate_open_pr():
    payload = {
        "incident_id": "inc-open-pr",
        "hypothesis": "Deploy code fix recommended",
        "confidence": 0.70,
        "recommended_action": "open_github_pr",
        "requires_human_approval": False,
        "reasoning": "Generate PR fix",
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Opened PR #45", duration_seconds=1.0
    )

    with (
        patch("remediator.server.prompt_human", return_value=True),
        patch("remediator.server.open_pr", return_value=mock_action_result) as mock_open_pr,
    ):
        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        mock_open_pr.assert_called_with(
            repo="neuroops-project/neuroops",
            title="remediation: config patch for backend incident",
            body="Generate PR fix",
            branch="remediation-inc-open-pr",
            files={
                "cluster/apps/manifests.yaml": "# Auto-remediation patch\n# Incident: inc-open-pr\n"
            },
        )


def test_remediate_verification_fail_warning():
    payload = {
        "incident_id": "inc-restart-verify-fail",
        "hypothesis": "OOMKill backend",
        "confidence": 0.85,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "OOM detected",
        "alert": {
            "id": "alert-789",
            "service": "backend",
            "severity": "P1",
            "timestamp": 1234567.8,
            "metric_snapshot": {"memory": 1.0},
            "anomaly_score": -0.8,
        },
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Successfully restarted backend pod", duration_seconds=1.2
    )

    with (
        patch("remediator.server.restart_pod", return_value=mock_action_result),
        patch("remediator.server.verify_resolution", return_value=False) as mock_verify,
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "warning: incident verification failed" in data["action_taken"].lower()
        assert mock_verify.called


def test_remediate_flapping_lockout():
    from remediator.server import flapping_history

    flapping_history.clear()

    payload = {
        "incident_id": "inc-flap-test",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.85,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 5,
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Scaled replicas to 5", duration_seconds=1.5
    )

    with patch("remediator.server.scale_deployment", return_value=mock_action_result):
        # First action: Success
        res1 = client.post("/remediate", json=payload)
        assert res1.status_code == 200
        assert res1.json()["success"] is True

        # Second action: Success
        res2 = client.post("/remediate", json=payload)
        assert res2.status_code == 200
        assert res2.json()["success"] is True

        # Third action within 10m window: Should trigger Flapping Lockout (False)
        res3 = client.post("/remediate", json=payload)
        assert res3.status_code == 200
        data = res3.json()
        assert data["success"] is False
        assert "Flapping Lockout Active" in data["action_taken"]


def test_remediate_slack_approval_then_retry_executes():
    payload = {
        "incident_id": "inc-slack-approve",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
        "auto_approve": True,
    }
    mock_action_result = ActionResult(
        success=True, action_taken="Rolled back deployment", duration_seconds=1.0
    )

    with patch("remediator.server.prompt_human", return_value=False):
        first = client.post("/remediate", json=payload)
        assert first.status_code == 200
        assert first.json()["success"] is False

    slack_payload = json.dumps(
        {"actions": [{"value": "approved", "block_id": "approval_inc-slack-approve"}]}
    )
    with patch.dict(os.environ, {"NEUROOPS_API_KEY": "", "SLACK_SIGNING_SECRET": ""}):
        callback = client.post("/slack/interactions", data={"payload": slack_payload})
    assert callback.status_code == 200
    assert callback.json()["status"] == "ok"

    with (
        patch("remediator.server.prompt_human") as mock_prompt,
        patch("remediator.server.rollback_deployment", return_value=mock_action_result),
    ):
        retry = client.post("/remediate", json=payload)
        assert retry.status_code == 200
        assert retry.json()["success"] is True
        assert mock_prompt.called is False


def test_remediate_low_confidence_requires_approval():
    payload = {
        "incident_id": "inc-low-confidence",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.40,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
    }
    with patch("remediator.server.prompt_human", return_value=False) as mock_prompt:
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert mock_prompt.called is True


def test_remediate_uses_rate_limiter_decorator():
    limiter.enabled = True
    payload = {
        "incident_id": "inc-rate-limit-wrapper",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.85,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 3,
    }
    mock_action_result = ActionResult(
        success=True, action_taken="Scaled replicas to 3", duration_seconds=1.0
    )
    with patch("remediator.server.scale_deployment", return_value=mock_action_result):
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    assert response.json()["success"] is True


def test_slack_interactions_verifies_signature():
    secret = "test-signing-secret"
    body = urllib.parse.urlencode(
        {
            "payload": json.dumps(
                {
                    "actions": [
                        {"value": "approved", "block_id": "approval_inc-slack-signed"}
                    ]
                }
            )
        }
    )
    timestamp = str(int(time.time()))
    base = f"v0:{timestamp}:{body}"
    signature = "v0=" + hmac.new(
        secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": signature,
    }
    with patch.dict(
        os.environ, {"NEUROOPS_API_KEY": "", "SLACK_SIGNING_SECRET": secret}
    ):
        invalid = client.post(
            "/slack/interactions", content=body, headers={**headers, "X-Slack-Signature": "v0=bad"}
        )
        assert invalid.status_code == 401
        valid = client.post("/slack/interactions", content=body, headers=headers)
        assert valid.status_code == 200
        assert valid.json()["status"] == "ok"


def test_actions_require_api_key_when_configured():
    with patch.dict(os.environ, {"NEUROOPS_API_KEY": "secret-key"}):
        assert client.get("/actions").status_code == 401
        assert client.get("/actions", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/actions", headers={"X-API-Key": "secret-key"}).status_code == 200
        assert client.get("/health").status_code == 200


def test_remediate_denied_by_protected_namespace(monkeypatch):
    monkeypatch.setenv("REMEDIATION_PROTECTED_NAMESPACES", "prod,kube-system")
    payload = {
        "incident_id": "inc-protected-ns",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.95,
        "recommended_action": "restart",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "namespace": "prod",
    }
    with patch("remediator.server.restart_pod") as mock_restart:
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "Denied by policy" in data["action_taken"]
    assert data["metadata"]["policy_decision"] == "deny"
    assert mock_restart.called is False


def test_remediate_denied_by_max_replicas(monkeypatch):
    monkeypatch.setenv("REMEDIATION_MAX_REPLICAS", "5")
    payload = {
        "incident_id": "inc-too-many-replicas",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.95,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 10,
    }
    with patch("remediator.server.scale_deployment") as mock_scale:
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert "outside the allowed range" in response.json()["action_taken"]
    assert mock_scale.called is False


def test_remediate_dry_run_request_flag(monkeypatch):
    monkeypatch.delenv("DRY_RUN", raising=False)
    payload = {
        "incident_id": "inc-dry-run",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.95,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 4,
        "dry_run": True,
    }
    with patch("remediator.server.scale_deployment") as mock_scale:
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["metadata"]["dry_run"] is True
    assert data["metadata"]["execution_id"].startswith("rem-")
    assert mock_scale.called is False


def test_policy_endpoint_returns_effective_policy():
    response = client.get("/policy")
    assert response.status_code == 200
    data = response.json()
    assert "restart" in data["autonomous_actions"]
    assert "protected_namespaces" in data
    assert "confidence_threshold" in data
    assert "max_replicas" in data


def test_approval_api_persists_and_consumes_approval(monkeypatch):
    payload = {
        "incident_id": "inc-api-approval",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
    }
    with patch("remediator.server.prompt_human", return_value=False):
        first = client.post("/remediate", json=payload)
        assert first.status_code == 200
        assert first.json()["success"] is False

    approvals = client.get("/approvals").json()
    record = next(item for item in approvals if item["incident_id"] == "inc-api-approval")
    assert record["status"] == "pending"
    assert record["payload"]["reasoning"] == "Suspect deployment found"

    decision = client.post(
        "/approvals/inc-api-approval", json={"decision": "approved", "source": "api"}
    )
    assert decision.status_code == 200
    assert decision.json()["status"] == "approved"

    # Simulate a process restart: clear the in-memory cache and load from SQLite.
    approval_records.clear()
    mock_result = ActionResult(
        success=True, action_taken="Rolled back deployment", duration_seconds=1.0
    )
    with (
        patch("remediator.server.prompt_human") as mock_prompt,
        patch("remediator.server.rollback_deployment", return_value=mock_result),
    ):
        retry = client.post("/remediate", json=payload)
    assert retry.status_code == 200
    assert retry.json()["success"] is True
    assert mock_prompt.called is False
    assert retry.json()["metadata"]["approval_source"] == "api"

    remaining = client.get("/approvals").json()
    assert all(item["incident_id"] != "inc-api-approval" for item in remaining)


def test_approval_evidence_must_match_request_target():
    payload = {
        "incident_id": "inc-evidence-binding",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
    }
    with (
        patch("remediator.server.prompt_human", return_value=False),
        patch("remediator.server.send_slack_alert"),
    ):
        first = client.post("/remediate", json=payload)
    assert first.status_code == 200
    assert first.json()["success"] is False

    decision = client.post(
        "/approvals/inc-evidence-binding", json={"decision": "approved", "source": "api"}
    )
    assert decision.status_code == 200
    assert decision.json()["status"] == "approved"

    mock_result = ActionResult(
        success=True, action_taken="Rolled back deployment", duration_seconds=0.2
    )
    tampered = {**payload, "deployment_name": "other-deploy"}
    with patch("remediator.server.rollback_deployment", return_value=mock_result) as mock_rollback:
        blocked = client.post("/remediate", json=tampered)
    assert blocked.status_code == 200
    assert blocked.json()["success"] is False
    assert "does not match" in blocked.json()["action_taken"]
    assert blocked.json()["metadata"]["blocked_by"] == "approval_evidence_mismatch"
    mock_rollback.assert_not_called()

    remaining = client.get("/approvals").json()
    record = next(item for item in remaining if item["incident_id"] == "inc-evidence-binding")
    assert record["status"] == "approved"

    with patch("remediator.server.rollback_deployment", return_value=mock_result) as mock_rollback:
        retry = client.post("/remediate", json=payload)
    assert retry.status_code == 200
    assert retry.json()["success"] is True
    mock_rollback.assert_called_once()


def test_consume_approval_is_atomic_across_store_instances(tmp_path):
    db_path = str(tmp_path / "remediator.db")
    stores = [RemediationStore(db_path) for _ in range(2)]
    now = time.time()
    stores[0].save_approval(
        {
            "incident_id": "inc-store-race",
            "action": "rollback",
            "status": "approved",
            "source": "api",
            "payload": {"incident_id": "inc-store-race"},
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 600,
        }
    )

    worker_count = 8
    barrier = threading.Barrier(worker_count)

    def worker(index):
        barrier.wait()
        return stores[index % len(stores)].consume_approval("inc-store-race", "rollback")

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(pool.map(worker, range(worker_count)))

    claimed = [item for item in results if item is not None]
    assert len(claimed) == 1
    assert claimed[0]["source"] == "api"
    assert stores[0].get_approval("inc-store-race") is None
    assert stores[1].get_approval("inc-store-race") is None


def test_concurrent_approved_retries_execute_once(tmp_path, monkeypatch):
    shared_store = RemediationStore(str(tmp_path / "remediator.db"))
    monkeypatch.setattr("remediator.server.remediation_store", shared_store)
    payload = {
        "incident_id": "inc-concurrent-approval",
        "hypothesis": "Deploy failure on backend",
        "confidence": 0.89,
        "recommended_action": "rollback",
        "requires_human_approval": False,
        "reasoning": "Suspect deployment found",
        "deployment_name": "backend-deploy",
    }
    now = time.time()
    shared_store.save_approval(
        {
            "incident_id": payload["incident_id"],
            "action": "rollback",
            "status": "approved",
            "source": "api",
            "payload": payload,
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 600,
        }
    )
    approval_records.clear()

    mock_result = ActionResult(
        success=True, action_taken="Rolled back deployment", duration_seconds=0.2
    )
    barrier = threading.Barrier(2)
    call_lock = threading.Lock()
    execution_count = 0

    def slow_rollback(**kwargs):
        nonlocal execution_count
        with call_lock:
            execution_count += 1
        time.sleep(0.3)
        return mock_result

    def send_retry():
        barrier.wait()
        return client.post("/remediate", json=payload)

    with (
        patch("remediator.server.prompt_human", return_value=False),
        patch("remediator.server.send_slack_alert"),
        patch("remediator.server.rollback_deployment", side_effect=slow_rollback),
    ):
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: send_retry(), range(2)))

    assert all(response.status_code == 200 for response in responses)
    successes = [response.json() for response in responses if response.json()["success"]]
    assert len(successes) == 1
    assert execution_count == 1
    remaining = shared_store.get_approval(payload["incident_id"])
    # The losing request may create a fresh pending record, but no approved
    # record may remain after the single execution.
    assert remaining is None or remaining["status"] == "pending"


def test_remediate_rollout_restart_dispatch():
    payload = {
        "incident_id": "inc-rollout-restart",
        "hypothesis": "CrashLoopBackOff on backend",
        "confidence": 0.85,
        "recommended_action": "rollout_restart",
        "requires_human_approval": False,
        "reasoning": "Backend pods need a rolling restart",
        "deployment_name": "backend-deploy",
    }
    mock_result = ActionResult(
        success=True, action_taken="Restarted deployment", duration_seconds=1.0
    )
    with (
        patch(
            "remediator.server.rollout_restart_deployment", return_value=mock_result
        ) as mock_rollout,
        patch("remediator.server.restart_pod") as mock_restart,
    ):
        response = client.post("/remediate", json=payload)
    assert response.status_code == 200
    assert response.json()["success"] is True
    mock_rollout.assert_called_with(namespace="neuroops-demo", deployment_name="backend-deploy")
    assert mock_restart.called is False


def test_remediate_postmortem_generation(tmp_path):
    from remediator.server import flapping_history

    flapping_history.clear()

    payload = {
        "incident_id": "inc-postmortem-test",
        "hypothesis": "High CPU load on backend",
        "confidence": 0.85,
        "recommended_action": "scale",
        "requires_human_approval": False,
        "reasoning": "backend CPU usage > 90%",
        "replicas": 5,
    }

    mock_action_result = ActionResult(
        success=True, action_taken="Scaled replicas to 5", duration_seconds=1.5
    )

    with (
        patch("remediator.server.scale_deployment", return_value=mock_action_result),
        patch("remediator.postmortem.os.makedirs") as mock_makedirs,
        patch("builtins.open", create=True) as mock_open,
    ):

        response = client.post("/remediate", json=payload)
        assert response.status_code == 200
        assert mock_makedirs.called
        assert mock_open.called
