from runbooks import match_runbook
from state import AgentState
from tracing import traced_node


@traced_node("runbook_advisor")
async def runbook_advisor_node(state: AgentState) -> dict:
    """Matches diagnostic evidence to the best response runbook."""
    alert = state["alert"]
    findings = {
        "detective": state.get("detective_findings"),
        "topologist": state.get("topologist_findings"),
        "historian": state.get("historian_findings"),
        "logs": state.get("log_findings"),
        "hypothesis": state.get("hypothesis"),
    }
    match = match_runbook(alert.service, alert.metric_snapshot, findings)
    return {"runbook_findings": match}
