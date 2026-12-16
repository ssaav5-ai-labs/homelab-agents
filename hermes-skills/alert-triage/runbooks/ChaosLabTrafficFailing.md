# ChaosLabTrafficFailing

**Fires when:** more than half of loadgen's requests to podinfo in `chaos-lab` have failed for at least a minute (2-minute window). The SLI is the load generator's own success ratio (client side), so timeouts and refused connections count as errors as well as 5xx.

## Checks
1. List podinfo's and loadgen's pods: Ready state, restarts, age. Check the Argo CD Application's sync and health.
2. Read loadgen's recent logs and sort its errors by kind: **timeouts**, **connection refused**, **5xx**, **DNS failures**.
3. Read podinfo's recent logs. Check that the podinfo Service has endpoints and that they match the Ready pods.
4. Check whether another namespace has an alert that started within a few minutes of this one. If so, it's a correlated incident: say so in the first line.

## What the evidence means
- **5xx from podinfo:** the server is failing. Follow podinfo's own logs, readiness and restarts.
- **Connection refused, or no endpoints:** nothing is listening. Look at the pods' readiness and the Service's selector.
- **DNS failures:** name resolution inside the cluster.
- **Only timeouts, while every pod is Running and Ready, the Service has endpoints and podinfo's logs are clean:** traffic between the client and the server is blocked or dropped on the network path. This holds even when the NetworkPolicies you can list look like they allow it. Report it as a network-path problem with that evidence, and propose no action.

Report only what the evidence shows. If the cause isn't visible, say what you checked and that the cause is unknown.
