import time
from datetime import datetime, timezone

from kubernetes import client

from remediator.actions import (
    ActionResult,
    error_details,
    get_action_timeout_seconds,
    is_not_found,
    k8s_configured,
    logger,
    skipped_not_found,
    timeout_result,
)


def rollout_restart_deployment(namespace: str, deployment_name: str) -> ActionResult:
    """Restarts every pod of a deployment with a rolling update and waits for readiness."""
    logger.info(
        "Starting rollout_restart_deployment action",
        namespace=namespace,
        deployment_name=deployment_name,
    )
    start_time = time.time()

    if not k8s_configured:
        logger.info(
            "remediator mock: rollout_restart_deployment execution",
            namespace=namespace,
            deployment_name=deployment_name,
        )
        time.sleep(0.5)
        return ActionResult(
            success=True,
            action_taken=(
                f"Mock: Restarted deployment '{deployment_name}' in namespace '{namespace}' "
                "with a rolling restart (Mock Mode)."
            ),
            duration_seconds=time.time() - start_time,
        )

    try:
        apps_v1 = client.AppsV1Api()

        try:
            apps_v1.read_namespaced_deployment(name=deployment_name, namespace=namespace)
        except Exception as exc:
            status_code, _ = error_details(exc)
            if is_not_found(exc):
                logger.warning(
                    "Rollout restart skipped because target deployment was not found",
                    namespace=namespace,
                    deployment=deployment_name,
                    status=status_code,
                )
                return skipped_not_found(start_time)
            raise

        restarted_at = datetime.now(timezone.utc).isoformat()
        body = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "kubectl.kubernetes.io/restartedAt": restarted_at,
                            "neuroops.io/remediation-action": "rollout_restart",
                        }
                    }
                }
            }
        }
        logger.info("Patching deployment template to trigger rolling restart", deployment=deployment_name)
        apps_v1.patch_namespaced_deployment(name=deployment_name, namespace=namespace, body=body)

        timeout = get_action_timeout_seconds()
        rollout_complete = False
        while True:
            now = time.time()
            if now - start_time >= timeout:
                break
            time.sleep(2)
            try:
                updated_dep = apps_v1.read_namespaced_deployment(
                    name=deployment_name, namespace=namespace
                )
                status = updated_dep.status
                spec = updated_dep.spec
                observed_generation = status.observed_generation or 0
                generation = updated_dep.metadata.generation or 0
                updated_replicas = status.updated_replicas or 0
                desired_replicas = spec.replicas or 0
                ready_replicas = status.ready_replicas or 0
                available_replicas = status.available_replicas or 0
                if (
                    observed_generation >= generation
                    and updated_replicas == desired_replicas
                    and ready_replicas == desired_replicas
                    and available_replicas == desired_replicas
                ):
                    rollout_complete = True
                    break
            except Exception as exc:
                status_code, reason = error_details(exc)
                logger.warning(
                    "Error checking rollout restart status",
                    namespace=namespace,
                    deployment=deployment_name,
                    status=status_code,
                    reason=reason,
                )

        duration = now - start_time
        if rollout_complete:
            return ActionResult(
                success=True,
                action_taken=(
                    f"Successfully restarted deployment '{deployment_name}' in namespace "
                    f"'{namespace}' with a rolling restart and verified healthy rollout."
                ),
                duration_seconds=duration,
                metadata={"restarted_at": restarted_at},
            )
        result = timeout_result(start_time, duration)
        result.action_taken = "rollout status verification timed out"
        result.metadata = {"restarted_at": restarted_at}
        return result
    except Exception as exc:
        duration = time.time() - start_time
        status_code, reason = error_details(exc)
        logger.error(
            "Failed to execute rollout_restart_deployment",
            namespace=namespace,
            deployment=deployment_name,
            status=status_code,
            reason=reason,
        )
        return ActionResult(
            success=False,
            action_taken=(
                f"Failed to restart deployment '{deployment_name}' in namespace "
                f"'{namespace}': {reason}"
            ),
            duration_seconds=duration,
        )
