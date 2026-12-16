# ChaosLabPodNotReady

**Fires when:** a pod in `chaos-lab` or `chaos-lab-b` hasn't been Ready for 5 minutes, or no podinfo pod in the namespace is Ready (`scope: deployment`).

## Checks
1. List the namespace's pods with their Ready state, restarts and age. Note which pods are not Ready and since when.
2. For each pod that isn't Ready, describe it: the readiness probe, its last failure message and status code, container state, and events.
3. Read the pod's recent logs. Compare the pod's spec with its Deployment's template (image, env, probes, resources).
4. Check whether another namespace has an alert that started within a few minutes of this one. If so, it's a correlated incident: say so in the first line, and the multi-namespace signature in `remediate` comes first.

## What the evidence means
- **Running, not Ready, readiness probe failing with a 5xx, clean logs, spec matches the Deployment, another replica healthy:** the application itself reports not-ready. Say that, with the probe status and the matching spec as evidence.
- **Waiting or CrashLoopBackOff:** read the previous container's logs and the last termination reason. That is the root cause to report, not the readiness.
- **Pending:** scheduling, from the events (resources, node selector, taints).
- **No podinfo pod at all:** the Deployment's replicas and its ReplicaSet events.

Report only what the evidence shows. If the cause isn't visible, say what you checked and that the cause is unknown.
