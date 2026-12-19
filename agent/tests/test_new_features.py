import time

import pytest
from agents.capacity import capacity_planner_node
from agents.runbook import runbook_advisor_node
from fastapi.testclient import TestClient
from incident_store import IncidentStore
from main import app, incident_store
from runbooks import get_runbook, list_runbooks, match_runbook
from state import Alert

client = TestClient(app)


def make_alert(service="backend", snapshot=None, anomaly_score=-0.6):
    return Alert(
        id=f"alert-new-{int(time.time() * 1000)}",
        service=service,
        severity="P1",
        timestamp=time.time(),
        metric_snapshot=snapshot or {"cpu_usage": 0.92, "memory_usage": 0.5},
        anomaly_score=anomaly_score,
    )


@pytest.mark.asyncio
async def test_capacity_planner_detects_saturation_and_recommends_scale():
    alert = make_alert(snapshot={"cpu_usage": 96.0, "memory_usage": 90.0})
    res = await capacity_planner_node({"alert": alert, "incident_id": "inc-cap"})
    findings = res["capacity_findings"]
    assert findings["pressure_level"] in ("high", "critical")
    assert findings["recommended_focus"] == "scale"
    assert findings["suggested_replicas"] >= 2
    assert findings["headroom_percent"] <= 10.0


@pytest.mark.asyncio
async def test_capacity_planner_low_load_is_monitor():
    alert = make_alert(snapshot={"cpu_usage": 5.0, "memory_usage": 10.0})
    res = await capacity_planner_node({"alert": alert, "incident_id": "inc-low"})
    findings = res["capacity_findings"]
    assert findings["pressure_level"] == "low"
    assert findings["recommended_focus"] == "monitor"
    assert findings["suggested_replicas"] is None


@pytest.mark.asyncio
async def test_runbook_advisor_matches_database_runbook():
    alert = make_alert(
        service="backend",
        snapshot={"cpu_usage": 0.3, "memory_usage": 0.4},
    )
    state = {
        "alert": alert,
        "incident_id": "inc-rb-db",
        "detective_findings": {"evidence": "psycopg2 connection pool timed out"},
        "log_findings": {"reasoning": "sqlalchemy OperationalError on database-stub"},
        "topologist_findings": {},
        "historian_findings": {},
    }
    res = await runbook_advisor_node(state)
    findings = res["runbook_findings"]
    assert findings["runbook_id"] == "rb-database-connections"
    assert findings["steps"]
    assert findings["verification_steps"]
    assert findings["rollback_steps"]


def test_runbook_catalog_and_fallback():
    runbooks = list_runbooks()
    assert len(runbooks) >= 6
    assert get_runbook("rb-crashloop-restart") is not None
    assert get_runbook("missing-runbook") is None

    fallback = match_runbook("unknown-service", {}, {})
    assert fallback["runbook_id"] == "rb-generic-triage"
    match = match_runbook("backend", {"pod_restarts": 5}, {"reasoning": "CrashLoopBackOff"})
    assert match["runbook_id"] == "rb-crashloop-restart"


def test_runbook_endpoints():
    listed = client.get("/runbooks")
    assert listed.status_code == 200
    assert any(item["id"] == "rb-crashloop-restart" for item in listed.json())

    one = client.get("/runbooks/rb-crashloop-restart")
    assert one.status_code == 200
    assert one.json()["title"]

    missing = client.get("/runbooks/rb-missing")
    assert missing.status_code == 404


def _save_incident(incident_id):
    incident_store.save_incident(
        incident_id=incident_id,
        service="backend",
        alert_id="alert-report",
        hypothesis="Database connection pool exhausted",
        confidence=0.88,
        recommended_action="restart",
        requires_human_approval=False,
        reasoning="Backend logs show psycopg2 timeout",
        tokens_used=1200,
        remediation_result={"success": True, "action_taken": "Restarted pod"},
        trace_timeline=[
            {
                "step": 1,
                "agent": "supervisor_init",
                "action": "Initialized investigation.",
            }
        ],
        alert_timestamp=time.time(),
        resolved_at=time.time(),
        mttr_seconds=42.0,
        metric_snapshot={"cpu_usage": 0.4},
        model_used="claude-sonnet-4-6",
    )


def test_feedback_loop_and_accuracy():
    incident_id = f"inc-feedback-{int(time.time() * 1000)}"
    _save_incident(incident_id)

    missing = client.post(
        "/incidents/inc-no-such-incident/feedback",
        json={"diagnosis_correct": False},
    )
    assert missing.status_code == 404

    saved = client.post(
        f"/incidents/{incident_id}/feedback",
        json={
            "diagnosis_correct": False,
            "actual_root_cause": "Database disk pressure",
            "notes": "Pool timeout was a symptom",
        },
    )
    assert saved.status_code == 200
    assert saved.json()["diagnosis_correct"] is False

    stats = client.get("/analytics/feedback")
    assert stats.status_code == 200
    stats_data = stats.json()
    assert stats_data["total_feedback"] >= 1
    assert incident_id in stats_data["incorrect_incident_ids"]
    assert 0.0 <= stats_data["accuracy"] <= 1.0


def test_slo_report_and_report_export(tmp_path):
    store = IncidentStore(str(tmp_path / "agent.db"))
    store.save_incident(
        incident_id="inc-slo-met",
        service="backend",
        alert_id="alert-met",
        hypothesis="Restart",
        confidence=0.9,
        recommended_action="restart",
        requires_human_approval=False,
        reasoning="ok",
        tokens_used=100,
        remediation_result=None,
        trace_timeline=[],
        mttr_seconds=100.0,
    )
    store.save_incident(
        incident_id="inc-slo-breach",
        service="backend",
        alert_id="alert-breach",
        hypothesis="Scale",
        confidence=0.9,
        recommended_action="scale",
        requires_human_approval=False,
        reasoning="slow",
        tokens_used=100,
        remediation_result=None,
        trace_timeline=[],
        mttr_seconds=1000.0,
    )
    report = store.get_slo_report(sla_threshold_seconds=300.0, error_budget_target=0.99)
    assert report["total_resolved"] == 2
    assert report["sla_breaches"] == 1
    assert report["availability"] == pytest.approx(0.5)
    assert report["status"] == "exhausted"

    incident_id = f"inc-report-{int(time.time() * 1000)}"
    _save_incident(incident_id)
    export = client.get(f"/incidents/{incident_id}/report")
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/markdown")
    assert f"# Incident Report: {incident_id}" in export.text
    assert "Database connection pool exhausted" in export.text
    assert "supervisor_init" in export.text

    missing = client.get("/incidents/inc-no-report/report")
    assert missing.status_code == 404

    slo = client.get("/analytics/slo")
    assert slo.status_code == 200
    assert "error_budget_remaining_pct" in slo.json()
