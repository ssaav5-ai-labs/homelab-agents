"""Real adapter implementations for the chaos runner ports.

Each is a thin wrapper around a Kubernetes, HTTP, or environment client.
Tests never use these; ``--dry-run`` wires fakes instead.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from typing import Any

from sre_crews.lab_remediate import State

from .ports import PodInfo

logger = logging.getLogger("chaos-runner.adapters")


# ---------------------------------------------------------------------------
# K8sCluster
# ---------------------------------------------------------------------------


class K8sCluster:
    """Kubernetes cluster operations via the ``kubernetes`` Python client."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.core = k8s.CoreV1Api()
        self.apps = k8s.AppsV1Api()
        self.custom = k8s.CustomObjectsApi()

    async def list_pods(self, namespace: str, selector: str) -> list[PodInfo]:
        items = self.core.list_namespaced_pod(namespace, label_selector=selector).items
        out = []
        for p in items:
            ip = p.status.pod_ip or ""
            node = p.spec.node_name or ""
            ready = any(c.type == "Ready" and c.status == "True" for c in p.status.conditions or [])
            phase = p.status.phase or "Unknown"
            restarts = 0
            for cs in p.status.container_statuses or []:
                restarts += cs.restart_count
            out.append(
                PodInfo(
                    name=p.metadata.name,
                    ip=ip,
                    node=node,
                    ready=ready,
                    restarts=restarts,
                    phase=phase,
                )
            )
        return out

    async def get_deployment(self, namespace: str, name: str) -> dict[str, Any]:
        from kubernetes.client.exceptions import ApiException

        try:
            d = self.apps.read_namespaced_deployment(name, namespace)
        except ApiException as exc:
            raise ValueError(f"deployment {namespace}/{name}: {exc}") from exc
        return self.apps.api_client.sanitize_for_serialization(d)

    async def patch_deployment(self, namespace: str, name: str, patch: dict[str, Any]) -> None:
        # The client would send a dict as application/json-patch+json (the first type
        # it lists), which the API server rejects; containers must merge by name.
        self.apps.patch_namespaced_deployment(
            name, namespace, patch, _content_type="application/strategic-merge-patch+json"
        )

    async def delete_pod(self, namespace: str, name: str) -> None:
        self.core.delete_namespaced_pod(name, namespace)

    async def app_status(self, app: str) -> tuple[str, str]:
        from kubernetes.client.exceptions import ApiException

        try:
            a = self.custom.get_namespaced_custom_object(
                "argoproj.io", "v1alpha1", "argocd", "applications", app
            )
        except ApiException as exc:
            logger.warning("app_status '%s' failed: %s", app, exc)
            return ("Unknown", "Unknown")
        status = a.get("status", {})
        return (
            status.get("sync", {}).get("status", "Unknown"),
            status.get("health", {}).get("status", "Unknown"),
        )


# ---------------------------------------------------------------------------
# HttpPodHttp
# ---------------------------------------------------------------------------


class HttpPodHttp:
    """HTTP client to podinfo pods."""

    async def post(self, ip: str, port: int, path: str) -> int:
        from urllib.request import Request, urlopen

        url = f"http://{ip}:{port}{path}"
        req = Request(url, data=b"", method="POST")
        try:
            resp = urlopen(req, timeout=5)  # noqa: S310
            return resp.getcode()
        except Exception as exc:
            logger.warning("POST %s failed: %s", url, exc)
            return 0


# ---------------------------------------------------------------------------
# K8sChaosObjects
# ---------------------------------------------------------------------------


class K8sChaosObjects:
    """Chaos Mesh custom resources (StressChaos, NetworkChaos, PodChaos)."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.custom = k8s.CustomObjectsApi()

    async def create(self, kind: str, namespace: str, name: str, spec: dict[str, Any]) -> None:
        plural = _kind_plural(kind)
        body = {
            "apiVersion": "chaos-mesh.org/v1alpha1",
            "kind": kind,
            "metadata": {"name": name, "namespace": namespace},
            "spec": spec,
        }
        self.custom.create_namespaced_custom_object(
            "chaos-mesh.org", "v1alpha1", namespace, plural, body
        )

    async def delete(self, kind: str, namespace: str, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        plural = _kind_plural(kind)
        try:
            self.custom.delete_namespaced_custom_object(
                "chaos-mesh.org", "v1alpha1", namespace, plural, name
            )
        except ApiException as exc:
            if exc.status == 404:
                return
            raise


def _kind_plural(kind: str) -> str:
    mapping = {
        "StressChaos": "stresschaos",
        "NetworkChaos": "networkchaos",
        "PodChaos": "podchaos",
    }
    return mapping.get(kind, kind.lower() + "s")


# ---------------------------------------------------------------------------
# K8sRemediationLog
# ---------------------------------------------------------------------------


class K8sRemediationLog:
    """Read lab-remediate pod logs and ConfigMap state."""

    def __init__(self) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()
        except Exception:  # noqa: BLE001
            k8s_config.load_kube_config()
        self.core = k8s.CoreV1Api()

    async def records(self, since: datetime) -> list[dict[str, Any]]:
        since_seconds = max(1, int(time.time() - since.timestamp()) + 1)
        log = ""
        try:
            pods = self.core.list_namespaced_pod("sre", label_selector="app=lab-remediate").items
            for pod in pods:
                log += self.core.read_namespaced_pod_log(
                    pod.metadata.name, "sre", since_seconds=since_seconds
                )
                log += "\n"
        except Exception as exc:  # noqa: BLE001
            logger.warning("remediation log read failed: %s", exc)
            return []

        records = []
        for line in log.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if "action" not in obj or "policy" not in obj:
                continue
            records.append(obj)
        return records

    async def breaker(self) -> tuple[str, str]:
        try:
            cm = self.core.read_namespaced_config_map("lab-remediate-state", "sre")
            raw = (cm.data or {}).get("state", "")
            state = State.from_json(raw)
            return (state.breaker, state.breaker_reason)
        except Exception as exc:  # noqa: BLE001
            logger.warning("breaker state read failed: %s", exc)
            return ("open", "unreadable")


# ---------------------------------------------------------------------------
# GrafanaAlerts
# ---------------------------------------------------------------------------


class GrafanaAlerts:
    """Fetch firing alerts from Grafana Prometheus API."""

    def __init__(self) -> None:
        self._url = os.environ.get("GRAFANA_URL", "")
        self._token = os.environ.get("GRAFANA_TOKEN", "")

    async def firing(self, since: datetime) -> list[dict[str, Any]]:
        from urllib.request import Request, urlopen

        # Unverified against Grafana Cloud: which ruler API lists these alerts is
        # checked in step 9's dry run; the path is configurable until then.
        path = os.environ.get("GRAFANA_ALERTS_PATH", "/api/prometheus/grafana/api/v1/alerts")
        url = f"{self._url}{path}"
        req = Request(url)
        req.add_header("Authorization", f"Bearer {self._token}")
        try:
            resp = urlopen(req, timeout=10)  # noqa: S310
            data = json.loads(resp.read())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Grafana alerts fetch failed: %s", exc)
            return []

        alerts = []
        for a in data.get("data", {}).get("alerts", []):
            if a.get("state") != "firing":
                continue
            active_at = a.get("activeAt")
            if not active_at:
                continue
            try:
                at = datetime.fromisoformat(active_at.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if at < since:
                continue
            alerts.append(
                {
                    "alertname": a.get("labels", {}).get("alertname", ""),
                    "labels": a.get("labels", {}),
                    "startsAt": at,
                }
            )
        return alerts


# ---------------------------------------------------------------------------
# Stubs for adapters that need a later PR
# ---------------------------------------------------------------------------


class HermesStatusStub:
    async def lab_remediate_connected(self) -> bool:
        raise NotImplementedError("HermesStatus: real check needs Hermes API (later PR)")


class ReportSourceStub:
    async def report(
        self, since: datetime
    ) -> tuple[
        str | None, datetime | None, float | None, list[dict[str, Any]], dict[str, Any] | None
    ]:
        raise NotImplementedError("ReportSource: real fetch needs Hermes API (later PR)")


class SloStatusStub:
    async def burn_zero(self, namespace: str) -> bool:
        raise NotImplementedError("SloStatus: real check needs Grafana SLO API (later PR)")


class JudgeStub:
    async def verdict(
        self, fault: dict[str, Any], report: str | None, observations: list[dict[str, Any]]
    ) -> str | None:
        raise NotImplementedError("Judge: real LLM call is a later PR")


class InventoryStub:
    async def rank(self, exclude_windows: list[tuple[datetime, datetime]]) -> list[str]:
        raise NotImplementedError("Inventory: real ranking needs cluster access (later PR)")
