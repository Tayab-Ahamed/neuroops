import hashlib
import hmac
import json
import os
import socket
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal

import anyio
from auth import validate_api_key, verify_api_key
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

# Import actions, verifier, and human loop
from remediator.actions import ActionResult, k8s_configured, logger
from remediator.actions.open_github_pr import open_pr
from remediator.actions.patch_configmap import patch_configmap
from remediator.actions.restart_pod import restart_pod
from remediator.actions.rollback_deploy import rollback_deployment
from remediator.actions.rollout_restart import rollout_restart_deployment
from remediator.actions.scale_replicas import scale_deployment
from remediator.human_loop import prompt_human
from remediator.policy import (
    evaluate_policy,
    get_policy_snapshot,
)
from remediator.store import RemediationStore
from remediator.verifier import verify_resolution

# Prometheus metrics instrumentation
try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Counter,
        Histogram,
        generate_latest,
    )

    _prom_registry = CollectorRegistry()
    REMEDIATION_REQUESTS = Counter(
        "neuroops_remediation_requests_total",
        "Total number of /remediate requests received",
        registry=_prom_registry,
    )
    REMEDIATION_SUCCESS = Counter(
        "neuroops_remediation_success_total",
        "Total number of successful remediation actions",
        ["action_type"],
        registry=_prom_registry,
    )
    REMEDIATION_FAILURE = Counter(
        "neuroops_remediation_failure_total",
        "Total number of failed or rejected remediation actions",
        ["reason"],
        registry=_prom_registry,
    )
    REMEDIATION_LATENCY = Histogram(
        "neuroops_remediation_latency_seconds",
        "Latency of remediation action execution",
        buckets=[0.5, 1, 5, 10, 30, 60, 120],
        registry=_prom_registry,
    )
    FLAPPING_LOCKOUTS = Counter(
        "neuroops_flapping_lockouts_total",
        "Number of times anti-flapping lockout was triggered",
        registry=_prom_registry,
    )
    _prom_enabled = True
except ImportError:
    _prom_enabled = False
    _prom_registry = None

# Global history registry of actions taken
actions_history: list[ActionResult] = []
# Global registry of remediation execution timestamps per service for anti-flapping
flapping_history: dict[str, list[float]] = {}
# Server-side approval cache: incident_id -> decision record (also persisted in SQLite)
approval_records: dict[str, dict[str, Any]] = {}
remediation_store = RemediationStore()


class AlertModel(BaseModel):
    id: str
    service: str
    severity: str
    timestamp: float
    metric_snapshot: dict[str, float]
    anomaly_score: float


class RemediationRequest(BaseModel):
    incident_id: str
    hypothesis: str
    confidence: float
    recommended_action: str
    requires_human_approval: bool
    reasoning: str

    # Optional extensions for precise orchestrator control
    alert: AlertModel | dict[str, Any] | None = None
    namespace: str | None = "neuroops-demo"
    pod_name: str | None = None
    deployment_name: str | None = None
    replicas: int | None = None
    patch: dict[str, Any] | None = None
    repo: str | None = None
    dry_run: bool = False
    # Deprecated: kept for request compatibility. The server never uses this flag to bypass approval.
    auto_approve: bool = False


class HealthResponse(BaseModel):
    status: str
    actions_count: int
    k8s_configured: bool
    k8s_context: str = "(current-context)"


class SlackInteractionResponse(BaseModel):
    status: str
    message: str


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    source: str = "api"


def internal_error(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"error": "internal_server_error", "message": detail},
    )


def normalize_action(action: str) -> str:
    return action.strip().lower()


def is_known_action(action: str) -> bool:
    action_type = normalize_action(action)
    return (
        action_type == "none"
        or "restart" in action_type
        or "rollback" in action_type
        or "scale" in action_type
        or "patch_configmap" in action_type
        or "open_pr" in action_type
        or "open_github_pr" in action_type
    )


def _approval_ttl_seconds() -> float:
    raw = os.getenv("SLACK_APPROVAL_TTL_SECONDS", "1800")
    try:
        return max(1.0, float(raw))
    except ValueError:
        logger.warning("Invalid SLACK_APPROVAL_TTL_SECONDS value, using default", value=raw)
        return 1800.0


def action_requires_human_approval(request: RemediationRequest) -> bool:
    """Compatibility helper backed by the server policy engine."""
    return evaluate_policy(request).decision == "require_approval"


def _get_approval(incident_id: str) -> dict[str, Any] | None:
    # Always read from the shared database. Another remediator pod may have
    # recorded or consumed the decision since this pod last looked.
    record = remediation_store.get_approval(incident_id)
    if record is not None:
        approval_records[incident_id] = record
    else:
        approval_records.pop(incident_id, None)
    if record and record.get("expires_at", 0.0) <= time.time():
        _clear_approval(incident_id)
        return None
    return record


def _set_approval(
    incident_id: str,
    action: str | None,
    decision: str,
    source: str | None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = time.time()
    record = _get_approval(incident_id) or {
        "incident_id": incident_id,
        "created_at": now,
    }
    if action is not None:
        record["action"] = normalize_action(action)
    if payload is not None:
        record["payload"] = payload
    record.update(
        {
            "status": decision,
            "source": source,
            "updated_at": now,
            "expires_at": now + _approval_ttl_seconds(),
        }
    )
    approval_records[incident_id] = record
    remediation_store.save_approval(record)
    return record


def _clear_approval(incident_id: str) -> None:
    approval_records.pop(incident_id, None)
    remediation_store.delete_approval(incident_id)


def _record_block(
    request: RemediationRequest,
    action: str,
    message: str,
    metadata: dict[str, Any],
) -> ActionResult:
    result = ActionResult(
        success=False, action_taken=message, duration_seconds=0.0, metadata=metadata
    )
    actions_history.append(result)
    remediation_store.record_action(
        incident_id=request.incident_id,
        service=extract_service_name(request.hypothesis, request.reasoning),
        action_type=normalize_action(action),
        success=False,
        action_taken=message,
        duration_seconds=0.0,
        metadata=metadata,
    )
    return result


def _record_approval_block(
    request: RemediationRequest, action: str, status_value: str, message: str
) -> ActionResult:
    return _record_block(
        request,
        action,
        message,
        {"requires_human_approval": True, "approval_status": status_value},
    )


def _tcp_connect_check(url: str, service_name: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        logger.warning("Startup dependency URL is invalid", service=service_name, url=url)
        return
    try:
        with socket.create_connection((host, port), timeout=3.0):
            logger.info("Startup dependency TCP check succeeded", service=service_name, url=url)
    except OSError as exc:
        logger.warning(
            "Startup dependency TCP check failed",
            service=service_name,
            url=url,
            timeout_seconds=3.0,
            error=str(exc),
        )


async def validate_startup_config() -> None:
    detector_url = os.getenv("DETECTOR_URL")
    agent_url = os.getenv("AGENT_URL")

    if not detector_url:
        detector_url = "http://localhost:8001"
        os.environ["DETECTOR_URL"] = detector_url
        logger.warning("DETECTOR_URL missing at startup; using local default", value=detector_url)
    if not agent_url:
        agent_url = "http://localhost:8002"
        os.environ["AGENT_URL"] = agent_url
        logger.warning("AGENT_URL missing at startup; using local default", value=agent_url)
    if os.getenv("HUMAN_APPROVAL_REQUIRED") is None:
        os.environ["HUMAN_APPROVAL_REQUIRED"] = "true"
        logger.warning(
            "HUMAN_APPROVAL_REQUIRED missing; defaulting to safe mode",
            HUMAN_APPROVAL_REQUIRED=True,
        )

    await anyio.to_thread.run_sync(_tcp_connect_check, detector_url, "detector")
    await anyio.to_thread.run_sync(_tcp_connect_check, agent_url, "agent")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await validate_startup_config()
    yield


app = FastAPI(
    title="NeuroOps Remediation Engine API",
    version="1.0.0",
    lifespan=lifespan,
)

# ── Rate limiting: 10 req/min on write endpoints ───────────────────────────────
limiter = Limiter(key_func=get_remote_address, default_limits=["60/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def extract_service_name(hypothesis: str, reasoning: str) -> str:
    """Helper to parse affected service name from hypothesis/reasoning text."""
    combined = (hypothesis + " " + reasoning).lower()
    if "database-stub" in combined:
        return "database-stub"
    elif "frontend" in combined:
        return "frontend"
    elif "backend" in combined:
        return "backend"
    return "backend"  # Default fallback


def _approval_target(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the fields that define which target an approval is valid for."""
    return {
        "action": normalize_action(str(payload.get("recommended_action") or "")),
        "service": extract_service_name(
            str(payload.get("hypothesis") or ""), str(payload.get("reasoning") or "")
        ),
        "namespace": str(payload.get("namespace") or "neuroops-demo").strip(),
        "pod_name": payload.get("pod_name") or None,
        "deployment_name": payload.get("deployment_name") or None,
        "replicas": payload.get("replicas"),
        "patch": payload.get("patch") or None,
        "repo": payload.get("repo") or None,
    }


def _approval_matches_request(record: dict[str, Any], request: RemediationRequest) -> bool:
    """Return True only when the stored approval evidence matches this request target."""
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return True  # Compatibility for approvals created before evidence was stored.
    return _approval_target(payload) == _approval_target(request.model_dump(mode="json"))


from remediator.chatops import send_slack_alert


@app.post(
    "/remediate",
    response_model=ActionResult,
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_api_key)],
)
@limiter.limit("10/minute")
async def remediate(request: Request, payload: RemediationRequest):
    if not is_known_action(payload.recommended_action):
        logger.warning(
            "Rejected remediation request with unknown action",
            incident_id=payload.incident_id,
            action=payload.recommended_action,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unknown remediation action",
        )
    try:
        return await _remediate_impl(payload)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Unexpected error while processing remediation request",
            incident_id=payload.incident_id,
            action=payload.recommended_action,
            error=str(exc),
            exc_info=True,
        )
        raise internal_error("Failed to process remediation request")


async def _remediate_impl(request: RemediationRequest) -> ActionResult:
    """
    Executes the recommended remediation action based on the RCA hypothesis.
    Invokes human-in-the-loop CLI prompts for actions requiring approval.
    """
    logger.info(
        "Received remediation request",
        incident_id=request.incident_id,
        action=request.recommended_action,
    )

    # 1. Server-side policy and approval gate
    execution_id = f"rem-{uuid.uuid4().hex[:12]}"
    policy = evaluate_policy(request)
    action_type = normalize_action(request.recommended_action)
    approval_source = "policy:autonomous"

    if policy.decision == "deny":
        logger.warning(
            "Remediation denied by server policy",
            incident_id=request.incident_id,
            action=request.recommended_action,
            reason=policy.reason,
        )
        return _record_block(
            request,
            request.recommended_action,
            f"Denied by policy: {policy.reason}",
            {
                "requires_human_approval": False,
                "approval_status": "denied",
                "policy_decision": policy.decision,
                "policy_reason": policy.reason,
                "execution_id": execution_id,
            },
        )

    approval_required = policy.decision == "require_approval"
    approval_pending_claim = False
    request_payload = request.model_dump(mode="json")

    if approval_required:
        record = _get_approval(request.incident_id)
        if record and record.get("action") and record["action"] != action_type:
            record = None
        if record and not _approval_matches_request(record, request):
            logger.warning(
                "Rejected request with mismatched approval evidence",
                incident_id=request.incident_id,
                action=action_type,
            )
            return _record_block(
                request,
                request.recommended_action,
                f"Rejected: Approval evidence for incident '{request.incident_id}' does not "
                "match this request target.",
                {
                    "requires_human_approval": True,
                    "approval_status": "mismatch",
                    "blocked_by": "approval_evidence_mismatch",
                    "policy_decision": policy.decision,
                    "policy_reason": policy.reason,
                    "execution_id": execution_id,
                },
            )

        if record and record.get("status") == "approved":
            approval_source = record.get("source") or "server"
            approval_pending_claim = True
            logger.info(
                "Server-side approval found, allowing remediation",
                incident_id=request.incident_id,
                approval_source=approval_source,
            )
        elif record and record.get("status") == "rejected":
            result = _record_approval_block(
                request,
                request.recommended_action,
                "rejected",
                f"Rejected: Action '{request.recommended_action}' rejected by human operator.",
            )
            return result
        elif record and record.get("status") == "pending":
            result = _record_approval_block(
                request,
                request.recommended_action,
                "pending",
                f"Pending approval: Action '{request.recommended_action}' for incident "
                f"'{request.incident_id}' is awaiting approval.",
            )
            return result
        else:
            # Create pending state before notifying so Slack callbacks can match the incident.
            _set_approval(
                request.incident_id,
                request.recommended_action,
                "pending",
                None,
                request_payload,
            )
            send_slack_alert(
                incident_id=request.incident_id,
                hypothesis=request.hypothesis,
                confidence=request.confidence,
                action=request.recommended_action,
                requires_human_approval=True,
            )
            logger.info(
                "Action requires human operator approval, invoking CLI loop",
                incident_id=request.incident_id,
            )
            # Run the blocking CLI prompt in a worker thread so Slack callbacks can arrive.
            approved = await anyio.to_thread.run_sync(
                prompt_human, request, request.recommended_action
            )
            if approved:
                _set_approval(
                    request.incident_id,
                    request.recommended_action,
                    "approved",
                    "cli",
                    request_payload,
                )
                approval_source = "cli"
            else:
                result = _record_approval_block(
                    request,
                    request.recommended_action,
                    "pending",
                    f"Rejected: Action '{request.recommended_action}' rejected by human operator "
                    "or timed out. Slack approval is pending for this incident.",
                )
                return result
    else:
        # Trigger ChatOps Alert (Slack notification / Fallback CLI logging)
        send_slack_alert(
            incident_id=request.incident_id,
            hypothesis=request.hypothesis,
            confidence=request.confidence,
            action=request.recommended_action,
            requires_human_approval=False,
        )

    # 2. Extract service and configurations
    service = extract_service_name(request.hypothesis, request.reasoning)
    namespace = request.namespace or "neuroops-demo"

    logger.info(
        "Parsed remediation target details",
        service=service,
        namespace=namespace,
        action_type=action_type,
    )

    # --- Anti-Flapping Filter Gate ---
    now = time.time()
    if service not in flapping_history:
        flapping_history[service] = remediation_store.recent_success_timestamps(
            service, within_seconds=600.0
        )

    # Purge historical entries older than 10 minutes (600 seconds)
    flapping_history[service] = [t for t in flapping_history[service] if now - t < 600.0]

    if len(flapping_history[service]) >= 2:
        logger.warn(
            "Anti-Flapping Lockout active on service!",
            service=service,
            action_count=len(flapping_history[service]),
        )
        if _prom_enabled:
            FLAPPING_LOCKOUTS.inc()
        result = ActionResult(
            success=False,
            action_taken=f"Rejected: Flapping Lockout Active on service '{service}'. Maximum auto-remediation rate exceeded (2 actions / 10m). Autonomous recovery suspended; escalated to human SRE.",
            duration_seconds=0.0,
        )
        actions_history.append(result)
        remediation_store.record_action(
            incident_id=request.incident_id,
            service=service,
            action_type=action_type,
            success=result.success,
            action_taken=result.action_taken,
            duration_seconds=result.duration_seconds,
            metadata={
                "requires_human_approval": approval_required,
                "approval_source": approval_source,
                "blocked_by": "flapping_lockout",
                "policy_decision": policy.decision,
                "policy_reason": policy.reason,
                "execution_id": execution_id,
            },
        )

        # Still generate a post-mortem report for the blocked action!
        from remediator.postmortem import generate_postmortem

        generate_postmortem(request, result)

        return result

    # Claim the human approval atomically before any execution. This prevents
    # concurrent retries (on this pod or another pod sharing the database) from
    # executing the same approved remediation twice.
    if approval_pending_claim:
        claimed = remediation_store.consume_approval(request.incident_id, action_type)
        approval_records.pop(request.incident_id, None)
        if claimed is None:
            logger.warning(
                "Approval was already consumed or expired before execution",
                incident_id=request.incident_id,
                action_type=action_type,
            )
            return _record_block(
                request,
                request.recommended_action,
                f"Rejected: Approval for incident '{request.incident_id}' was already "
                "used by another request or has expired.",
                {
                    "requires_human_approval": True,
                    "approval_status": "consumed",
                    "blocked_by": "approval_already_consumed",
                    "policy_decision": policy.decision,
                    "policy_reason": policy.reason,
                    "execution_id": execution_id,
                },
            )
        approval_source = claimed.get("source") or approval_source

    # Dry-Run mode validation (request flag or global environment switch)
    dry_run = request.dry_run or os.getenv("DRY_RUN", "false").lower() == "true"
    if dry_run:
        logger.info(
            "Dry-Run mode active. Skipping live cluster operations.",
            incident_id=request.incident_id,
        )

        # Simulate Canary Gate
        logger.info("[Canary Gate] Initiating canary scaling verification...", service=service)
        time.sleep(0.5)
        logger.info(
            "[Canary Gate] Canary verified stable. Promoting full remediation.", service=service
        )

        result = ActionResult(
            success=True,
            action_taken=f"[Dry-Run] Verified canary and successfully executed remediation '{request.recommended_action}' on service '{service}' in namespace '{namespace}'",
            duration_seconds=0.6,
        )

        # Log execution in flapping history
        flapping_history[service].append(time.time())

        dry_run_metadata = {
            "dry_run": True,
            "requires_human_approval": approval_required,
            "approval_source": approval_source,
            "policy_decision": policy.decision,
            "policy_reason": policy.reason,
            "execution_id": execution_id,
        }
        result.metadata = {**(result.metadata or {}), **dry_run_metadata}

        # Generate Post-Mortem Report
        from remediator.postmortem import generate_postmortem

        generate_postmortem(request, result)

        actions_history.append(result)
        remediation_store.record_action(
            incident_id=request.incident_id,
            service=service,
            action_type=action_type,
            success=result.success,
            action_taken=result.action_taken,
            duration_seconds=result.duration_seconds,
            metadata=dry_run_metadata,
        )
        return result

    result = None

    # 3. Decision Tree Router
    if "rollout" in action_type and "restart" in action_type:
        deployment_name = request.deployment_name or service
        result = rollout_restart_deployment(
            namespace=namespace, deployment_name=deployment_name
        )

    elif "restart" in action_type:
        pod_name = request.pod_name
        # If pod name is not supplied, locate it in the cluster using labels
        if not pod_name:
            if k8s_configured:
                try:
                    v1 = client.CoreV1Api()
                    pods = v1.list_namespaced_pod(
                        namespace=namespace, label_selector=f"app={service}"
                    )
                    if pods.items:
                        pod_name = pods.items[0].metadata.name
                        logger.info(
                            "Resolved target pod name via labels",
                            pod_name=pod_name,
                            service=service,
                        )
                    else:
                        pod_name = f"{service}-pod-fallback"
                except (ApiException, Exception) as e:
                    logger.warning(
                        "Could not query pods to resolve name, falling back",
                        error=str(e),
                    )
                    pod_name = f"{service}-pod-fallback"
            else:
                pod_name = f"{service}-pod-mock"

        result = restart_pod(namespace=namespace, pod_name=pod_name)

    elif "rollback" in action_type:
        deployment_name = request.deployment_name or service
        result = rollback_deployment(namespace=namespace, deployment_name=deployment_name)

    elif "scale" in action_type:
        deployment_name = request.deployment_name or service
        replicas = request.replicas if request.replicas is not None else 3
        result = scale_deployment(
            namespace=namespace, deployment_name=deployment_name, replicas=replicas
        )

    elif "patch_configmap" in action_type:
        cm_name = request.deployment_name or f"{service}-config"
        patch_data = request.patch or {"data": {"LOG_LEVEL": "INFO"}}
        result = patch_configmap(namespace=namespace, name=cm_name, patch=patch_data)

    elif "open_pr" in action_type or "open_github_pr" in action_type:
        repo = request.repo or "neuroops-project/neuroops"
        branch = f"remediation-{request.incident_id}"
        files = {
            "cluster/apps/manifests.yaml": f"# Auto-remediation patch\n# Incident: {request.incident_id}\n"
        }
        result = open_pr(
            repo=repo,
            title=f"remediation: config patch for {service} incident",
            body=request.reasoning,
            branch=branch,
            files=files,
        )

    else:
        # Action is 'none' or unknown - escalate to human operator
        logger.info(
            "Remediation escalated (none/unknown action proposed)", incident_id=request.incident_id
        )
        result = ActionResult(
            success=True,
            action_taken=f"Escalated: No automated remediation executed for hypothesis '{request.hypothesis}'. Reason: action was '{request.recommended_action}'.",
            duration_seconds=0.0,
        )

    # 4. Post-Action Verification
    if result.success and request.alert:
        logger.info(
            "Action executed successfully, verifying alert clearance...",
            incident_id=request.incident_id,
        )
        resolved = verify_resolution(request.alert)
        if not resolved:
            result.success = False
            result.action_taken += " (Warning: incident verification failed/timed out)"

    # Record execution timestamp for flapping registry on success
    if result.success:
        flapping_history[service].append(time.time())
        if _prom_enabled:
            REMEDIATION_SUCCESS.labels(action_type=action_type).inc()
            REMEDIATION_LATENCY.observe(result.duration_seconds)
    elif not result.success:
        if _prom_enabled:
            REMEDIATION_FAILURE.labels(reason="action_failed").inc()

    execution_metadata = {
        "requires_human_approval": approval_required,
        "approval_source": approval_source,
        "namespace": namespace,
        "policy_decision": policy.decision,
        "policy_reason": policy.reason,
        "execution_id": execution_id,
        "dry_run": dry_run,
    }
    result.metadata = {**(result.metadata or {}), **execution_metadata}

    # Generate Post-Mortem RCA Report
    from remediator.postmortem import generate_postmortem

    generate_postmortem(request, result)

    # Record action history
    actions_history.append(result)
    remediation_store.record_action(
        incident_id=request.incident_id,
        service=service,
        action_type=action_type,
        success=result.success,
        action_taken=result.action_taken,
        duration_seconds=result.duration_seconds,
        metadata=execution_metadata,
    )
    logger.info(
        "Remediation execution completed", success=result.success, action_taken=result.action_taken
    )
    return result


@app.get("/health", response_model=HealthResponse, status_code=status.HTTP_200_OK)
async def health():
    try:
        return {
            "status": "ok",
            "actions_count": len(remediation_store.list_actions(limit=1000)),
            "k8s_configured": k8s_configured,
        }
    except Exception as exc:
        logger.error("Failed to return remediator health", error=str(exc), exc_info=True)
        raise internal_error("Failed to return remediator health")


@app.get("/metrics", status_code=status.HTTP_200_OK)
async def prometheus_metrics():
    """Exposes Prometheus-format metrics for scraping by Grafana / kube-prometheus."""
    try:
        if not _prom_enabled:
            return Response(content="# prometheus_client not installed", media_type="text/plain")
        return Response(
            content=generate_latest(_prom_registry),
            media_type=CONTENT_TYPE_LATEST,
        )
    except Exception as exc:
        logger.error("Failed to generate remediator metrics", error=str(exc), exc_info=True)
        raise internal_error("Failed to generate remediator metrics")


@app.get(
    "/actions",
    response_model=list[ActionResult],
    response_model_exclude_none=True,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_api_key)],
)
async def get_actions(
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
):
    """Returns the history of all remediation actions executed."""
    try:
        if actions_history:
            return actions_history[offset : offset + limit]
        persisted = remediation_store.list_actions(limit=limit, offset=offset)
        return [
            ActionResult(
                success=item["success"],
                action_taken=item["action_taken"],
                duration_seconds=item["duration_seconds"],
                metadata=item["metadata"],
            )
            for item in persisted
        ]
    except Exception as exc:
        logger.error(
            "Failed to return remediation actions",
            limit=limit,
            offset=offset,
            error=str(exc),
            exc_info=True,
        )
        raise internal_error("Failed to return remediation actions")


@app.get("/policy", dependencies=[Depends(verify_api_key)])
async def get_policy():
    """Returns the effective server-side remediation policy."""
    return get_policy_snapshot()


@app.get("/approvals", dependencies=[Depends(verify_api_key)])
async def list_approvals(
    limit: int = Query(default=100, ge=1, le=500),
    status_filter: str | None = Query(default=None, alias="status"),
):
    """Lists approval records that have not expired, including request evidence."""
    now = time.time()
    approvals: list[dict[str, Any]] = []
    for record in remediation_store.list_approvals(limit=limit):
        if record.get("expires_at", 0.0) <= now:
            _clear_approval(record["incident_id"])
            continue
        if status_filter and record.get("status") != status_filter:
            continue
        approval_records[record["incident_id"]] = record
        approvals.append(record)
    return approvals


@app.post("/approvals/{incident_id}", dependencies=[Depends(verify_api_key)])
async def decide_approval(incident_id: str, payload: ApprovalDecisionRequest):
    """Records an approve/reject decision for a pending remediation from the API."""
    record = _get_approval(incident_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Approval record not found or expired")
    updated = _set_approval(incident_id, None, payload.decision, payload.source)
    logger.info(
        "Recorded API approval decision",
        incident_id=incident_id,
        decision=payload.decision,
        source=payload.source,
    )
    return updated


@app.post(
    "/slack/interactions",
    response_model=SlackInteractionResponse,
    status_code=status.HTTP_200_OK,
)
async def slack_interactions(request: Request):
    """Records a server-side approval decision from a Slack button callback."""
    try:
        body = await request.body()

        signing_secret = os.getenv("SLACK_SIGNING_SECRET", "")
        if signing_secret:
            timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
            signature = request.headers.get("X-Slack-Signature", "")
            try:
                if abs(time.time() - int(timestamp)) > 300:
                    raise HTTPException(status_code=401, detail="Stale Slack request timestamp")
            except ValueError:
                raise HTTPException(status_code=401, detail="Invalid Slack request timestamp")
            base = b"v0:" + timestamp.encode("utf-8") + b":" + body
            expected = (
                "v0="
                + hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
            )
            if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
                raise HTTPException(status_code=401, detail="Invalid Slack request signature")
        else:
            # Local/API-key mode. In production, configure SLACK_SIGNING_SECRET so Slack
            # callbacks can be verified without sharing the service API key.
            validate_api_key(request.headers.get("X-API-Key"))

        body_str = body.decode("utf-8")
        parsed = urllib.parse.parse_qs(body_str)
        payload_list = parsed.get("payload")
        if not payload_list:
            return {"status": "error", "message": "No payload found"}

        payload = payload_list[0]
        data = json.loads(payload)
        actions = data.get("actions", []) if isinstance(data, dict) else []
        if not actions or not isinstance(actions[0], dict):
            return {"status": "error", "message": "No actions found"}

        action_val = actions[0].get("value")  # "approved" or "rejected"
        block_id = actions[0].get("block_id", "")  # "approval_{incident_id}"
        incident_id = (
            block_id[len("approval_") :]
            if isinstance(block_id, str) and block_id.startswith("approval_")
            else ""
        )

        if action_val not in ("approved", "rejected"):
            raise HTTPException(status_code=400, detail="Unknown Slack approval action")
        if not incident_id:
            raise HTTPException(status_code=400, detail="Missing incident ID in Slack payload")

        existing = _get_approval(incident_id)
        existing_action = existing.get("action") if existing else None
        _set_approval(incident_id, existing_action, action_val, "slack")

        logger.info(
            "Recorded Slack approval decision",
            incident_id=incident_id,
            action_value=action_val,
        )

        return {
            "status": "ok",
            "message": f"Remediation {action_val} recorded for incident {incident_id}",
        }
    except HTTPException:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning("Failed to parse Slack interaction payload", error=str(e))
        raise HTTPException(status_code=400, detail="Invalid interaction payload")
    except Exception as exc:
        logger.error(
            "Unexpected Slack interaction handling failure",
            error=str(exc),
            exc_info=True,
        )
        raise internal_error("Failed to process Slack interaction")
