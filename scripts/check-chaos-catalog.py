#!/usr/bin/env python3
"""Check the chaos fault catalog against its blast-radius rules.

Fails (exit 1) when a fault:
  - targets an excluded node or namespace, unless the catalog's
    `exclusions.exceptions` names that exact fault, namespace and selector;
  - has no expected signal;
  - has no expected action, or one outside the allowed set;
  - composes or schedules a fault id that doesn't exist.

Usage:
  scripts/check-chaos-catalog.py [CATALOG]      # default chaos/catalog.yaml

CI runs it through crews/tests/test_chaos_catalog.py.
  scripts/check-chaos-catalog.py --self-test    # prove the checks catch bad entries
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import yaml

# The floor, whatever the file says: these can never be targets (handbook,
# design-chaos-remediation-loop.md, "Never in the catalog").
REQUIRED_EXCLUDED_NODES = {"k3s-03"}
REQUIRED_EXCLUDED_NAMESPACES = {
    "kube-system",
    "hermes",
    "sre",
    "argocd",
    "career",
    "llm-gateway",
}
ALLOWED_ACTIONS = {
    "none",
    "delete_pod",
    "restart_workload",
    "sync_app",
    "cordon_node",
    "uncordon_node",
    "pr",
    "page",
}
# The only exception allowed in an excluded namespace: one Traefik pod.
ALLOWED_EXCEPTIONS = {("kube-system", (("app.kubernetes.io/name", "traefik"),))}


def _selector_key(selector: dict | None) -> tuple:
    return tuple(sorted((selector or {}).items()))


def _targets(fault: dict) -> list[dict]:
    return [t for t in (fault.get("target"), fault.get("peer")) if isinstance(t, dict)]


def _strings(obj) -> list[str]:
    """Every string anywhere inside obj (keys and values)."""
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for k, v in obj.items() for s in _strings(k) + _strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    return []


def check(catalog: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(catalog, dict):
        return ["catalog is not a mapping"]

    excl = catalog.get("exclusions") or {}
    nodes = set(excl.get("nodes") or []) | REQUIRED_EXCLUDED_NODES
    namespaces = set(excl.get("namespaces") or []) | REQUIRED_EXCLUDED_NAMESPACES

    exceptions = {}
    for exc in excl.get("exceptions") or []:
        key = (exc.get("namespace"), _selector_key(exc.get("selector")))
        if key not in ALLOWED_EXCEPTIONS:
            errors.append(f"exception {exc!r} is not the allowed Traefik pod exception")
            continue
        exceptions[(exc.get("fault"),) + key] = True

    faults = catalog.get("faults")
    if not isinstance(faults, list) or not faults:
        return errors + ["catalog has no faults"]

    ids = [f.get("id") for f in faults if isinstance(f, dict)]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        errors.append(f"duplicate fault ids: {sorted(dupes)}")
    known = set(ids)

    for fault in faults:
        fid = fault.get("id") or "<no id>"
        if not fault.get("id"):
            errors.append("a fault has no id")

        signals = fault.get("expected_signal")
        if not isinstance(signals, list) or not [s for s in signals if str(s).strip()]:
            errors.append(f"{fid}: no expected_signal")

        action = fault.get("expected_action")
        if action not in ALLOWED_ACTIONS:
            errors.append(f"{fid}: expected_action {action!r} not in {sorted(ALLOWED_ACTIONS)}")

        # Excluded nodes may not appear anywhere in a fault.
        for s in _strings(fault):
            for node in nodes:
                if node in s:
                    errors.append(f"{fid}: mentions excluded node {node}")

        compose = fault.get("compose")
        if compose is not None:
            for ref in compose:
                if ref not in known:
                    errors.append(f"{fid}: composes unknown fault {ref}")
            if _targets(fault):
                errors.append(f"{fid}: a composed fault takes its targets from its parts")
            continue

        targets = _targets(fault)
        if not targets:
            errors.append(f"{fid}: no target")
        for t in targets:
            ns = t.get("namespace")
            if not ns:
                errors.append(f"{fid}: a target has no namespace")
                continue
            if t.get("node") in nodes or t.get("nodeName") in nodes:
                errors.append(f"{fid}: targets excluded node {t.get('node') or t.get('nodeName')}")
            if not t.get("selector"):
                errors.append(f"{fid}: target in {ns} has no selector (whole-namespace faults are not allowed)")
            if ns in namespaces and (fid, ns, _selector_key(t.get("selector"))) not in exceptions:
                errors.append(f"{fid}: targets excluded namespace {ns}")

    cycles = catalog.get("cycles") or {}
    refs = list(cycles.get("every") or [])
    for part in ("held_out", "drill"):
        refs += list((cycles.get(part) or {}).get("faults") or [])
    for ref in refs:
        if ref not in known:
            errors.append(f"cycles: unknown fault {ref}")

    return errors


def self_test(catalog: dict) -> list[str]:
    """Each mutation must be caught; the real catalog must pass."""
    problems = []
    if errs := check(catalog):
        problems.append(f"the real catalog fails: {errs}")

    def first(c, fid):
        return next(f for f in c["faults"] if f["id"] == fid)

    def plain_fault(c):
        return next(f for f in c["faults"] if "compose" not in f and f.get("id") != "F7")

    cases = {
        "target in hermes": lambda c: plain_fault(c)["target"].update(namespace="hermes"),
        "target in llm-gateway": lambda c: plain_fault(c)["target"].update(namespace="llm-gateway"),
        "target on k3s-03": lambda c: plain_fault(c)["target"].update(node="k3s-03"),
        "k3s-03 in a recipe": lambda c: plain_fault(c)["inject"].update(recipe="cordon k3s-03"),
        "kube-system, not Traefik": lambda c: first(c, "F7")["target"].update(
            selector={"k8s-app": "kube-dns"}
        ),
        "kube-system under another id": lambda c: plain_fault(c)["target"].update(
            namespace="kube-system", selector={"app.kubernetes.io/name": "traefik"}
        ),
        "no expected signal": lambda c: plain_fault(c).pop("expected_signal"),
        "empty expected signal": lambda c: plain_fault(c).update(expected_signal=[]),
        "unknown action": lambda c: plain_fault(c).update(expected_action="drain_node"),
        "exclusions emptied": lambda c: (
            c["exclusions"].update(namespaces=[], nodes=[]),
            plain_fault(c)["target"].update(namespace="argocd"),
        ),
        "widened exception": lambda c: c["exclusions"]["exceptions"].append(
            {"fault": "F1", "namespace": "hermes", "selector": {"app": "hermes"}}
        ),
        "unknown composed fault": lambda c: next(
            f for f in c["faults"] if "compose" in f
        )["compose"].append("F99"),
    }
    for name, mutate in cases.items():
        bad = copy.deepcopy(catalog)
        mutate(bad)
        if not check(bad):
            problems.append(f"self-test case not caught: {name}")
        else:
            print(f"OK: catches {name}")
    return problems


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--self-test"]
    path = Path(args[0] if args else "chaos/catalog.yaml")
    catalog = yaml.safe_load(path.read_text())

    if "--self-test" in argv:
        problems = self_test(catalog)
        for p in problems:
            print(f"FAIL: {p}", file=sys.stderr)
        return 1 if problems else 0

    errors = check(catalog)
    for e in errors:
        print(f"FAIL: {e}", file=sys.stderr)
    if errors:
        return 1
    print(f"OK: {path} ({len(catalog['faults'])} faults) respects the exclusions")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
