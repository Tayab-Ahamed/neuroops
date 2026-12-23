import asyncio
import json
import os
import time
from typing import Any

import structlog
from agents.llm import get_llm_model_name
from auth import verify_api_key
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from graph import graph
from incident_store import IncidentStore
from memory import IncidentMemory, extract_metric_vector
from pydantic import BaseModel
from runbooks import get_runbook, list_runbooks
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from state import AgentState, Alert

# Prometheus metrics instrumentation
try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )

    _prom_registry = CollectorRegistry()
    RCA_REQUESTS = Counter(
        "neuroops_rca_requests_total",
        "Total number of /investigate requests received",
        registry=_prom_registry,
    )
    RCA_ERRORS = Counter(
        "neuroops_rca_errors_total",
        "Total number of failed /investigate requests",
        registry=_prom_registry,
    )
    RCA_LATENCY = Histogram(
        "neuroops_rca_latency_seconds",
        "Latency of RCA graph execution in seconds",
        buckets=[1, 5, 10, 30, 60, 120, 300],
        registry=_prom_registry,
    )
    TOKENS_TOTAL = Counter(
        "neuroops_agent_tokens_total",
        "Cumulative LLM tokens consumed by the agent",
        registry=_prom_registry,
    )
    INCIDENTS_STORED = Gauge(
        "neuroops_incidents_stored_total",
        "Total number of incidents stored in SQLite",
        registry=_prom_registry,
    )
    _prom_enabled = True
except ImportError:
    _prom_enabled = False
    _prom_registry = None

logger = structlog.get_logger()

app = FastAPI(
    title="NeuroOps Multi-Agent RCA API",
    version="1.0.0",
    description=(
        "Autonomous AI SRE engine — Multi-Agent Root Cause Analysis, "
        "MTTR analytics, SLA tracking, incident similarity search, and "
        "OpenTelemetry-traced LangGraph diagnostics."
    ),
)

# ── Rate limiting: 30 req/min per IP by default ───────────────────────────────
limiter = Limiter(key_func=get_remote_address, default_limits=["30/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Allow the local web-ui (file:// or localhost) to reach the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── SSE subscriber registry ────────────────────────────────────────────────────
# Each connected EventSource client gets its own asyncio.Queue.
# When an incident is saved we push the serialised payload to every queue.
_sse_subscribers: set[asyncio.Queue] = set()


def _sse_broadcast(payload: dict[str, Any]) -> None:
    """Push a JSON payload to every active SSE subscriber queue (fire-and-forget)."""
    data = json.dumps(payload, default=str)
    dead: set[asyncio.Queue] = set()
    for q in _sse_subscribers:
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            dead.add(q)  # client is too slow — remove it
    _sse_subscribers.difference_update(dead)


# Global dict to store incident trace reasoning history
incident_traces: dict[str, list[dict[str, Any]]] = {}
incident_store = IncidentStore()


class RootCauseHypothesis(BaseModel):
    incident_id: str
    hypothesis: str
    confidence: float
    recommended_action: str
    requires_human_approval: bool
    reasoning: str
    tokens_used: int = 0
    remediation_result: dict[str, Any] | None = None


class FeedbackRequest(BaseModel):
    diagnosis_correct: bool
    actual_root_cause: str | None = None
    notes: str | None = None


@app.post("/investigate", response_model=RootCauseHypothesis, dependencies=[Depends(verify_api_key)])
@limiter.limit("10/minute")
async def investigate(request: Request, alert: Alert, execute_remediation: bool = False):
    """Triggers the multi-agent LangGraph workflow to diagnose a Kubernetes incident."""
    logger.info(
        "Received alert for diagnostic investigation", alert_id=alert.id, service=alert.service
    )

    if _prom_enabled:
        RCA_REQUESTS.inc()

    import uuid

    incident_id = f"inc-{str(uuid.uuid4())[:8]}"
    t_start = time.time()

    # Initialize the input state
    initial_state: AgentState = {
        "incident_id": incident_id,
        "alert": alert,
        "detective_findings": None,
        "topologist_findings": None,
        "historian_findings": None,
        "log_findings": None,
        "capacity_findings": None,
        "runbook_findings": None,
        "hypothesis": None,
        "confidence": None,
        "recommended_action": None,
        "requires_human_approval": False,
        "reasoning": None,
        "tokens_used": 0,
        "execute_remediation": execute_remediation,
        "remediation_result": None,
        "similar_incidents": [],
        "complexity_score": 0.5,
    }

    try:
        # Execute LangGraph workflow synchronously with SQLite persistence config
        config = {"configurable": {"thread_id": incident_id}}
        final_state = await graph.ainvoke(initial_state, config=config)

        hypothesis = final_state.get("hypothesis") or "Unknown failure mode"
        confidence = final_state.get("confidence") or 0.0
        recommended_action = final_state.get("recommended_action") or "none"
        requires_human_approval = final_state.get("requires_human_approval") or False
        reasoning = final_state.get("reasoning") or "No detailed reasoning provided."
        tokens_used = int(final_state.get("tokens_used") or 0)
        remediation_result = final_state.get("remediation_result")
        complexity_score = float(final_state.get("complexity_score", 0.5))
        model_used = get_llm_model_name(complexity_score)

        # Save reasoning trace timeline
        trace_timeline = [
            {
                "step": 1,
                "agent": "supervisor_init",
                "action": "Initialized investigation and started OpenTelemetry root span.",
                "timestamp": alert.timestamp,
            },
            {
                "step": 2,
                "agent": "detective",
                "findings": final_state.get("detective_findings"),
                "action": "Analyzed Prometheus metric correlations across cluster service endpoints.",
            },
            {
                "step": 3,
                "agent": "topologist",
                "findings": final_state.get("topologist_findings"),
                "action": "Queried Jaeger trace dependency graphs to inspect latency bottlenecks.",
            },
            {
                "step": 4,
                "agent": "historian",
                "findings": final_state.get("historian_findings"),
                "action": "Inspected GitHub commit logs and deployment timelines.",
            },
            {
                "step": 5,
                "agent": "log_analyser",
                "findings": final_state.get("log_findings"),
                "action": "Scraped and parsed active container logs for unhandled exceptions.",
            },
            {
                "step": 6,
                "agent": "capacity_planner",
                "findings": final_state.get("capacity_findings"),
                "action": "Estimated resource pressure and scaling headroom from the alert snapshot.",
            },
            {
                "step": 7,
                "agent": "runbook_advisor",
                "findings": final_state.get("runbook_findings"),
                "action": "Matched incident evidence to a response runbook.",
            },
            {
                "step": 8,
                "agent": "supervisor_synthesize",
                "action": "Fused multiple diagnostic findings into root cause hypothesis.",
                "hypothesis": hypothesis,
                "confidence": confidence,
                "recommended_action": recommended_action,
                "requires_human_approval": requires_human_approval,
                "reasoning": reasoning,
            },
        ]
        incident_traces[incident_id] = trace_timeline

        # Compute MTTR: alert timestamp → resolution
        t_end = time.time()
        rca_duration = t_end - t_start
        mttr_seconds = t_end - float(alert.timestamp) if alert.timestamp else rca_duration

        if _prom_enabled:
            RCA_LATENCY.observe(rca_duration)
            TOKENS_TOTAL.inc(tokens_used)

        # Persist incident with full MTTR and metric snapshot
        incident_store.save_incident(
            incident_id=incident_id,
            service=alert.service,
            alert_id=alert.id,
            hypothesis=hypothesis,
            confidence=confidence,
            recommended_action=recommended_action,
            requires_human_approval=requires_human_approval,
            reasoning=reasoning,
            tokens_used=tokens_used,
            remediation_result=remediation_result,
            trace_timeline=trace_timeline,
            alert_timestamp=float(alert.timestamp),
            resolved_at=t_end,
            mttr_seconds=mttr_seconds,
            metric_snapshot=dict(alert.metric_snapshot),
            model_used=model_used,
        )

        # Store the resolved incident in RAG memory
        memory = IncidentMemory()
        vector = extract_metric_vector(alert.metric_snapshot)
        memory.store(
            incident_id=incident_id,
            hypothesis=hypothesis,
            action=recommended_action,
            outcome="resolved",
            metric_vector=vector,
        )

        # Broadcast the new incident to all SSE subscribers in real-time
        _sse_broadcast(
            {
                "incident_id": incident_id,
                "service": alert.service,
                "hypothesis": hypothesis,
                "confidence": confidence,
                "recommended_action": recommended_action,
                "requires_human_approval": requires_human_approval,
                "tokens_used": tokens_used,
                "mttr_seconds": round(mttr_seconds, 2),
                "created_at": int(float(alert.timestamp)),
                "status": "resolved",
                "trace": trace_timeline,
                "model_used": model_used,
            }
        )

        if _prom_enabled:
            INCIDENTS_STORED.set(len(incident_store.list_incidents(limit=10000)))

        logger.info(
            "Investigation completed successfully",
            incident_id=incident_id,
            hypothesis=hypothesis,
            confidence=confidence,
            mttr_seconds=round(mttr_seconds, 2),
        )

        return RootCauseHypothesis(
            incident_id=incident_id,
            hypothesis=hypothesis,
            confidence=confidence,
            recommended_action=recommended_action,
            requires_human_approval=requires_human_approval,
            reasoning=reasoning,
            tokens_used=tokens_used,
            remediation_result=remediation_result,
        )
    except Exception as e:
        if _prom_enabled:
            RCA_ERRORS.inc()
        logger.error("Failed executing RCA graph", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Diagnostic error")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "persisted_incidents": len(incident_store.list_incidents(limit=1000)),
    }


@app.get("/metrics")
async def prometheus_metrics():
    """Exposes Prometheus-format metrics for scraping by Grafana / kube-prometheus."""
    if not _prom_enabled:
        return Response(content="# prometheus_client not installed", media_type="text/plain")
    return Response(
        content=generate_latest(_prom_registry),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.get(
    "/incidents",
    response_model=list[dict[str, Any]],
    dependencies=[Depends(verify_api_key)],
)
async def list_incidents(limit: int = 100):
    return incident_store.list_incidents(limit=limit)


@app.get(
    "/incidents/{incident_id}",
    response_model=dict[str, Any],
    dependencies=[Depends(verify_api_key)],
)
async def get_incident(incident_id: str):
    """Returns the full details of a single incident, including its trace and metric snapshot."""
    logger.info("Requesting incident detail", incident_id=incident_id)
    inc = incident_store.get_incident(incident_id)
    if inc is None:
        raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found.")
    return inc


@app.get(
    "/incidents/{incident_id}/trace",
    response_model=list[dict[str, Any]],
    dependencies=[Depends(verify_api_key)],
)
async def get_incident_trace(incident_id: str):
    """Returns a step-by-step audit replay of the agent's reasoning steps for a given incident."""
    logger.info("Requesting incident trace", incident_id=incident_id)
    if incident_id in incident_traces:
        return incident_traces[incident_id]

    persisted_trace = incident_store.get_trace(incident_id)
    if persisted_trace is None:
        raise HTTPException(status_code=404, detail=f"Incident trace for {incident_id} not found.")
    return persisted_trace


@app.post(
    "/incidents/{incident_id}/replay",
    dependencies=[Depends(verify_api_key)],
)
async def replay_incident(incident_id: str):
    """Returns the persisted reasoning trace for interactive replay."""
    logger.info("Replaying incident trace", incident_id=incident_id)
    trace = incident_traces.get(incident_id)
    if trace is None:
        trace = incident_store.get_trace(incident_id)
    if trace is None:
        raise HTTPException(status_code=404, detail=f"Incident trace for {incident_id} not found.")
    return {
        "status": "ok",
        "incident_id": incident_id,
        "steps": trace,
        "step_count": len(trace),
    }


@app.get("/incidents/{incident_id}/similar", dependencies=[Depends(verify_api_key)])
async def get_similar_incidents(incident_id: str, top_k: int = 3):
    """
    Finds the top-k most similar past incidents using cosine similarity on metric snapshot vectors.
    Returns historical precedents with their diagnoses and recommended actions.
    The Supervisor agent uses this to gain historical context during diagnosis.
    """
    import json as _json
    import sqlite3 as _sqlite3

    db_path = os.getenv("AGENT_DB_PATH", "checkpoints/agent_incidents.db")
    metric_snapshot: dict[str, float] = {}
    try:
        with _sqlite3.connect(db_path) as conn:
            conn.row_factory = _sqlite3.Row
            row = conn.execute(
                "SELECT metric_snapshot_json FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
        if row and row["metric_snapshot_json"]:
            metric_snapshot = _json.loads(row["metric_snapshot_json"])
    except Exception:
        pass

    if not metric_snapshot:
        raise HTTPException(
            status_code=404, detail=f"Incident '{incident_id}' not found or has no metric snapshot."
        )

    similar = incident_store.find_similar_incidents(
        metric_snapshot=metric_snapshot,
        exclude_incident_id=incident_id,
        top_k=top_k,
    )
    return {
        "incident_id": incident_id,
        "top_k": top_k,
        "similar_incidents": [item for _, item in similar],
    }


# ── Analytics Endpoints ────────────────────────────────────────────────────────


@app.get("/analytics/mttr", dependencies=[Depends(verify_api_key)])
async def analytics_mttr():
    """
    Returns live benchmark MTTR metrics grouped by scenario, with speedup comparison.
    """
    return incident_store.get_mttr_analytics()


@app.get("/analytics/sla", dependencies=[Depends(verify_api_key)])
async def analytics_sla(threshold_seconds: float = 300.0):
    """
    Returns SLA breach statistics. Incidents exceeding `threshold_seconds` MTTR
    are considered SLA breaches. Target autonomous resolution rate is >= 70%.
    """
    return incident_store.get_sla_status(sla_threshold_seconds=threshold_seconds)


@app.get("/analytics/cost", dependencies=[Depends(verify_api_key)])
async def analytics_cost():
    """
    Returns detailed LLM billing analysis including routing breakdowns and Sonnet savings.
    """
    return incident_store.get_cost_analytics()


@app.get("/analytics/resolution", dependencies=[Depends(verify_api_key)])
async def analytics_resolution():
    """
    Returns autonomous resolution percentages over the last 7 calendar days.
    """
    return incident_store.get_resolution_analytics()


@app.get("/analytics/slo", dependencies=[Depends(verify_api_key)])
async def analytics_slo(
    sla_threshold_seconds: float = 300.0,
    slo_target: float = 0.99,
):
    """Returns availability, error-budget burn, and SLO status from resolved incidents."""
    return incident_store.get_slo_report(
        sla_threshold_seconds=sla_threshold_seconds,
        error_budget_target=slo_target,
    )


@app.post(
    "/incidents/{incident_id}/feedback",
    dependencies=[Depends(verify_api_key)],
)
async def submit_incident_feedback(incident_id: str, payload: FeedbackRequest):
    """Records operator feedback on diagnosis accuracy for an incident."""
    if incident_store.get_incident(incident_id) is None:
        raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found.")
    return incident_store.save_feedback(
        incident_id=incident_id,
        diagnosis_correct=payload.diagnosis_correct,
        actual_root_cause=payload.actual_root_cause,
        notes=payload.notes,
    )


@app.get("/analytics/feedback", dependencies=[Depends(verify_api_key)])
async def analytics_feedback():
    """Returns diagnosis accuracy from operator feedback."""
    return incident_store.get_feedback_stats()


@app.get("/runbooks", dependencies=[Depends(verify_api_key)])
async def api_list_runbooks():
    """Lists the built-in remediation runbook catalog."""
    return list_runbooks()


@app.get("/runbooks/{runbook_id}", dependencies=[Depends(verify_api_key)])
async def api_get_runbook(runbook_id: str):
    """Returns one runbook by id."""
    runbook = get_runbook(runbook_id)
    if runbook is None:
        raise HTTPException(status_code=404, detail=f"Runbook {runbook_id} not found.")
    return runbook


@app.get(
    "/incidents/{incident_id}/report",
    dependencies=[Depends(verify_api_key)],
)
async def get_incident_report(incident_id: str):
    """Exports a markdown incident report with trace and remediation details."""
    incident = incident_store.get_incident(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found.")
    lines = [
        f"# Incident Report: {incident_id}",
        "",
        f"- Service: {incident.get('service')}",
        f"- Alert ID: {incident.get('alert_id')}",
        f"- Confidence: {incident.get('confidence')}",
        f"- Recommended action: {incident.get('recommended_action')}",
        f"- Requires human approval: {incident.get('requires_human_approval')}",
        f"- MTTR seconds: {incident.get('mttr_seconds')}",
        f"- Model: {incident.get('model_used')}",
        "",
        "## Hypothesis",
        "",
        str(incident.get("hypothesis") or "Unknown failure mode"),
        "",
        "## Reasoning",
        "",
        str(incident.get("reasoning") or "No reasoning recorded."),
        "",
        "## Remediation Result",
        "",
        json.dumps(incident.get("remediation_result"), indent=2, default=str),
        "",
        "## Trace",
        "",
    ]
    for step in incident.get("trace") or []:
        agent = step.get("agent", "unknown")
        action = step.get("action", "")
        lines.append(f"### Step {step.get('step', '?')}: {agent}")
        lines.append("")
        lines.append(str(action))
        if step.get("findings"):
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(step["findings"], indent=2, default=str))
            lines.append("```")
        lines.append("")
    feedback = incident_store.get_feedback(incident_id)
    if feedback:
        lines.extend([
            "## Operator Feedback",
            "",
            f"- Diagnosis correct: {feedback['diagnosis_correct']}",
            f"- Actual root cause: {feedback.get('actual_root_cause')}",
            f"- Notes: {feedback.get('notes')}",
        ])
    return Response(content="\n".join(lines), media_type="text/markdown")


# ── Server-Sent Events ─────────────────────────────────────────────────────────


@app.get("/stream/incidents", dependencies=[Depends(verify_api_key)])
async def stream_incidents(request: Request):
    """
    SSE endpoint — streams new incidents to connected browser clients in real-time.
    Each event is a JSON object matching the incident card shape expected by the UI.
    The connection is kept alive with a comment heartbeat every 15 seconds so
    proxies and load-balancers do not close idle connections.
    """
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    _sse_subscribers.add(q)
    logger.info("SSE client connected", total_subscribers=len(_sse_subscribers))

    async def event_generator():
        try:
            # Send a hello comment so the browser knows the stream is open
            yield ": connected\n\n"
            while True:
                # Check if the client has disconnected
                if await request.is_disconnected():
                    break
                try:
                    # Wait up to 15 s for a new incident, then send a heartbeat
                    data = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except TimeoutError:
                    # Keep-alive heartbeat — SSE comment lines are ignored by browsers
                    yield ": heartbeat\n\n"
        finally:
            _sse_subscribers.discard(q)
            logger.info("SSE client disconnected", total_subscribers=len(_sse_subscribers))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
            "Access-Control-Allow-Origin": "*",
        },
    )
