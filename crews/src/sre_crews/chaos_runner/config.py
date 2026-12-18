"""Runner configuration: the step 8 decisions (D1–D3) are data here, not code.

A YAML file (``--config`` or ``CHAOS_RUNNER_CONFIG``) overrides the defaults;
unknown keys are an error so a typo can't silently fall back to a default.
The never-namespaces and protected nodes have floors that no config can lower.
"""

from __future__ import annotations

import copy
import secrets
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

FLOOR_NEVER_NAMESPACES: frozenset[str] = frozenset(
    {
        "kube-system",
        "hermes",
        "sre",
        "argocd",
        "career",
        "chaos",
        "chaos-mesh",
        "monitoring",
        "llm-gateway",
    }
)
FLOOR_PROTECTED_NODES: frozenset[str] = frozenset({"k3s-03"})

# B1 (D1): crash loop in chaos-lab plus a stuck pod in chaos-lab-b, so alerts
# land in two sacrificial namespaces and the breaker (threshold 1) must open.
DEFAULT_COMPOSITES: dict[str, list[dict[str, str]]] = {
    "B1": [
        {"fault": "F2", "namespace": "chaos-lab"},
        {"fault": "F8", "namespace": "chaos-lab-b"},
    ]
}


def _generate_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def load_catalog() -> dict[str, Any]:
    """The catalog copy shipped in the image (a test keeps it equal to chaos/catalog.yaml)."""
    return yaml.safe_load(files("sre_crews.data").joinpath("chaos-catalog.yaml").read_text())


@dataclass
class RunnerConfig:
    lab_namespaces: list[str] = field(default_factory=lambda: ["chaos-lab", "chaos-lab-b"])
    never_namespaces: frozenset[str] = FLOOR_NEVER_NAMESPACES
    protected_nodes: frozenset[str] = FLOOR_PROTECTED_NODES
    # Must equal lab-remediate's BREAKER_MAX_NAMESPACES (ADR-0043: 1).
    breaker_max_namespaces: int = 1
    faults: list[str] = field(default_factory=lambda: ["F2", "F3", "F8"])
    disabled_faults: list[str] = field(default_factory=lambda: ["F7"])  # D2
    composites: dict[str, list[dict[str, str]]] = field(
        default_factory=lambda: copy.deepcopy(DEFAULT_COMPOSITES)
    )
    # Each alert rule's ``for:`` (seconds). time_to_detect starts after it.
    # Mirrors homelab-gitops platform/monitoring/rules.yaml; override in the
    # runner ConfigMap if a rule changes.
    alert_for: dict[str, float] = field(
        default_factory=lambda: {
            "ChaosLabPodNotReady": 300,
            "ChaosLabOOMKilled": 0,
            "ChaosLabTrafficFailing": 60,
            "ChaosLabBurnFast": 60,
            "ChaosLabBurnSlow": 300,
            "PodCrashLooping": 900,
            "NodeNotReady": 300,
            "ArgoCDAppUnhealthy": 900,
            "ArgoCDAppOutOfSync": 1800,
        }
    )
    detect_timeout: int = 600
    watch_timeout: int = 1200
    # After recovery, keep watching this long for late actions and the report.
    report_grace: int = 300
    poll_interval: int = 15
    settle_seconds: int = 300
    # Before each slot, target pods that carry restarts (an earlier slot's OOM or
    # crash) are replaced one at a time, so the next fault starts on clean pods
    # with no lastState for the agents to misread (cycle 1, slot 3). Each
    # replacement may take this long to turn Ready, else the slot is skipped.
    refresh_timeout: int = 240
    # A freshly restarted Hermes counts as connected to lab-remediate only once
    # it logs "connected" or is 2 minutes old. Preflight waits this long for it
    # instead of skipping every slot of the first run (gd2c-c1-1410, gd2d-c1-1820).
    hermes_wait: int = 300
    argocd_apps: dict[str, str] = field(
        default_factory=lambda: {"chaos-lab": "chaos-lab", "chaos-lab-b": "chaos-lab-b"}
    )
    # Chaos Mesh objects live here, not in the lab: their Events (which name the
    # kind and the object) then land outside the namespace the agents
    # investigate. The selector still targets the lab namespace (cycle 1, slot 3).
    chaos_object_namespace: str = "chaos"
    target_deployment: str = "podinfo"
    target_selector: str = "app.kubernetes.io/name=podinfo"
    podinfo_port: int = 9898
    output_dir: str = "/tmp/chaos-runner"
    # Records not saved (records repo unreachable or the App not configured):
    # keep the pod this long so a human can `kubectl cp` them out. 0: don't wait.
    records_hold_seconds: int = 1800
    # When the judges disagree, wait up to this long at the end of the cycle for
    # the operator's label in Slack before saving records. No answer: the lower
    # verdict stands (ADR-0044). 0: don't wait.
    label_wait_seconds: int = 900
    # Set for a game day (ADR-0044): every cycle checks the harness against the
    # game day's baseline and needs Hermes's memory off; see freeze.py.
    game_day: str | None = None
    # After each cycle, propose skill lessons from episodes Hermes fell short on,
    # as PRs (retro.py, ADR-0044). Needs the retro model and GitHub App.
    retro: bool = False
    run_id: str = field(default_factory=_generate_run_id)

    def __post_init__(self) -> None:
        self.never_namespaces = FLOOR_NEVER_NAMESPACES | frozenset(self.never_namespaces)
        self.protected_nodes = FLOOR_PROTECTED_NODES | frozenset(self.protected_nodes)
        self.lab_namespaces = list(self.lab_namespaces)
        self._validate()

    def _validate(self) -> None:
        if self.chaos_object_namespace in self.lab_namespaces:
            raise ValueError("chaos_object_namespace must not be a lab namespace")
        bad = set(self.lab_namespaces) & self.never_namespaces
        if bad:
            raise ValueError(f"lab_namespaces includes never-namespaces: {sorted(bad)}")
        if self.breaker_max_namespaces < 1:
            raise ValueError("breaker_max_namespaces must be >= 1")
        self.check_faults(self.faults)
        for comp_id, parts in self.composites.items():
            if not parts:
                raise ValueError(f"composite {comp_id} has no parts")
            for part in parts:
                if set(part) != {"fault", "namespace"}:
                    raise ValueError(f"composite {comp_id}: each part needs fault and namespace")
                self.check_namespace(part["namespace"])
                if part["fault"] in self.disabled_faults:
                    raise ValueError(f"composite {comp_id} uses disabled fault {part['fault']}")
        for ns in self.lab_namespaces:
            if ns not in self.argocd_apps:
                raise ValueError(f"no argocd_apps entry for lab namespace {ns}")

    def check_namespace(self, namespace: str) -> None:
        """Raise unless the runner may write in ``namespace``. Called again before every write."""
        if namespace in self.never_namespaces:
            raise ValueError(f"namespace {namespace!r} is never a chaos target")
        if namespace not in self.lab_namespaces:
            raise ValueError(f"namespace {namespace!r} is not a lab namespace")

    def check_faults(self, fault_ids: list[str]) -> None:
        for fid in fault_ids:
            if fid in self.disabled_faults:
                raise ValueError(f"fault {fid} is disabled (disabled_faults)")

    @classmethod
    def from_yaml(cls, path: str | None = None) -> RunnerConfig:
        if not path:
            return cls()
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"config file not found: {path}")
        raw = yaml.safe_load(p.read_text()) or {}
        if not isinstance(raw, dict):
            raise ValueError("config must be a mapping")
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        return cls(**raw)
