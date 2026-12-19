import math

from state import AgentState
from tracing import traced_node


def _to_percent(value: float) -> float:
    """Normalize either a fraction (0..1) or a percentage (0..100) to percent."""
    value = float(value or 0.0)
    if 0.0 < value <= 1.0:
        return value * 100.0
    return value


@traced_node("capacity_planner")
async def capacity_planner_node(state: AgentState) -> dict:
    """Estimates resource saturation and headroom from the alert metric snapshot."""
    alert = state["alert"]
    snapshot = alert.metric_snapshot or {}

    cpu_pct = _to_percent(snapshot.get("cpu_usage", snapshot.get("cpu", 0.0)))
    memory_pct = _to_percent(snapshot.get("memory_usage", snapshot.get("memory", 0.0)))
    error_rate = float(snapshot.get("error_rate", 0.0) or 0.0)
    restarts = float(snapshot.get("pod_restarts", 0.0) or 0.0)

    pressure_score = min(
        100.0,
        0.40 * min(cpu_pct, 100.0)
        + 0.35 * min(memory_pct, 100.0)
        + 0.15 * min(max(error_rate, 0.0) * 100.0, 100.0)
        + 0.10 * min(restarts * 10.0, 100.0),
    )

    if pressure_score >= 80.0:
        level = "critical"
    elif pressure_score >= 60.0:
        level = "high"
    elif pressure_score >= 40.0:
        level = "medium"
    else:
        level = "low"

    if cpu_pct >= 85.0 or memory_pct >= 85.0:
        recommended_focus = "scale"
    elif restarts >= 3.0:
        recommended_focus = "restart"
    elif pressure_score >= 40.0:
        recommended_focus = "investigate"
    else:
        recommended_focus = "monitor"

    suggested_replicas = None
    if recommended_focus == "scale":
        suggested_replicas = max(2, min(20, math.ceil(pressure_score / 25.0)))

    findings = {
        "service": alert.service,
        "pressure_level": level,
        "pressure_score": round(pressure_score, 2),
        "cpu_percent": round(cpu_pct, 2),
        "memory_percent": round(memory_pct, 2),
        "error_rate": round(error_rate, 4),
        "pod_restarts": int(restarts),
        "headroom_percent": round(max(0.0, 100.0 - max(cpu_pct, memory_pct)), 2),
        "recommended_focus": recommended_focus,
        "suggested_replicas": suggested_replicas,
        "tokens_used": 0,
    }
    return {"capacity_findings": findings}
