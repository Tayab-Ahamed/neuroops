import time
from datetime import datetime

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


def restart_pod(namespace: str, pod_name: str) -> ActionResult:
    """
    Deletes the target pod (allowing K8s controller to recreate it)
    and waits for the new pod to be Ready.
    """
    logger.info("Starting restart_pod action", namespace=namespace, pod_name=pod_name)
    start_time = time.time()

    if not k8s_configured:
        logger.info(
            "remediator mock: restart_pod execution", namespace=namespace, pod_name=pod_name
        )
        # Simulate a small execution duration
        time.sleep(0.5)
        duration = time.time() - start_time
        return ActionResult(
            success=True,
            action_taken=f"Mock: Successfully restarted pod '{pod_name}' in namespace '{namespace}' (Mock Mode).",
            duration_seconds=duration,
        )

    try:
        v1 = client.CoreV1Api()

        # 1. Read pod to verify existence and get labels for recreation tracking.
        pod = None
        label_selector = ""
        try:
            pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)
            labels = pod.metadata.labels or {}
            label_selector = ",".join([f"{k}={v}" for k, v in labels.items()])
            logger.info("Retrieved pod labels for tracking", pod_name=pod_name, labels=labels)
        except Exception as exc:
            status_code, reason = error_details(exc)
            if is_not_found(exc):
                logger.warning(
                    "Pod restart skipped because target pod was not found",
                    namespace=namespace,
                    pod_name=pod_name,
                    status=status_code,
                )
                return skipped_not_found(start_time)
            logger.warning(
                "Failed to read pod metadata; continuing with pod name fallback",
                namespace=namespace,
                pod_name=pod_name,
                status=status_code,
                reason=reason,
            )

        if not label_selector:
            app_name = pod_name.split("-")[0]
            label_selector = f"app={app_name}"

        terminating = pod is not None and isinstance(
            getattr(pod.metadata, "deletion_timestamp", None), datetime
        )

        # 2. Delete the pod unless Kubernetes is already terminating it.
        if terminating:
            logger.info(
                "Pod already terminating; waiting for replacement readiness",
                namespace=namespace,
                pod_name=pod_name,
            )
        else:
            logger.info("Deleting namespaced pod", namespace=namespace, pod_name=pod_name)
            try:
                v1.delete_namespaced_pod(name=pod_name, namespace=namespace)
            except Exception as exc:
                status_code, reason = error_details(exc)
                if is_not_found(exc):
                    logger.warning(
                        "Pod disappeared before delete; waiting for replacement readiness",
                        namespace=namespace,
                        pod_name=pod_name,
                        status=status_code,
                    )
                else:
                    duration = time.time() - start_time
                    logger.error(
                        "Failed deleting pod",
                        namespace=namespace,
                        pod_name=pod_name,
                        status=status_code,
                        reason=reason,
                    )
                    return ActionResult(
                        success=False,
                        action_taken=(
                            f"Failed to restart pod '{pod_name}' in namespace "
                            f"'{namespace}': {reason}"
                        ),
                        duration_seconds=duration,
                    )

        # 3. Wait for the pod to be recreated and Ready.
        timeout = get_action_timeout_seconds()
        recreated_and_ready = False

        while True:
            now = time.time()
            if now - start_time >= timeout:
                break
            time.sleep(2)
            try:
                pods_list = v1.list_namespaced_pod(
                    namespace=namespace, label_selector=label_selector
                )
                if not pods_list.items:
                    continue

                all_ready = True
                found_new = False
                for p in pods_list.items:
                    # Check if pod is running and ready
                    phase = p.status.phase
                    if phase != "Running":
                        all_ready = False
                        continue

                    container_statuses = p.status.container_statuses or []
                    if not container_statuses:
                        all_ready = False
                        continue

                    for cs in container_statuses:
                        if not cs.ready:
                            all_ready = False
                            break

                    if p.metadata.name != pod_name:
                        found_new = True

                # If all current pods matching the selector are Running & Ready, and we either found a new pod
                # or the pod is healthy, we succeed!
                if all_ready and (found_new or len(pods_list.items) > 0):
                    recreated_and_ready = True
                    break
            except Exception as exc:
                status_code, reason = error_details(exc)
                logger.warning(
                    "Error listing pods during recreation check",
                    namespace=namespace,
                    pod_name=pod_name,
                    status=status_code,
                    reason=reason,
                )

        duration = now - start_time
        if recreated_and_ready:
            logger.info("Pod restart completed successfully", pod_name=pod_name, duration=duration)
            return ActionResult(
                success=True,
                action_taken=f"Successfully restarted pod '{pod_name}' in namespace '{namespace}' and verified Ready state.",
                duration_seconds=duration,
            )
        else:
            logger.error("Pod restart verification timed out", pod_name=pod_name, duration=duration)
            return timeout_result(start_time, duration)

    except Exception as exc:
        duration = time.time() - start_time
        status_code, reason = error_details(exc)
        logger.error(
            "Failed to execute restart_pod",
            namespace=namespace,
            pod_name=pod_name,
            status=status_code,
            reason=reason,
        )
        return ActionResult(
            success=False,
            action_taken=(
                f"Failed to restart pod '{pod_name}' in namespace '{namespace}': {reason}"
            ),
            duration_seconds=duration,
        )
