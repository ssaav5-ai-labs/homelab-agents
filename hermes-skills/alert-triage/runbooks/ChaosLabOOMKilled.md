# ChaosLabOOMKilled

**Fires when:** a container in `chaos-lab` or `chaos-lab-b` was OOM-killed in the last 10 minutes and has restarted.

## Checks
1. Describe the pod: the container's last termination reason and exit code, restarts, memory request and limit.
2. Current memory use of the pod (`kubectl top pod`), against its limit.
3. The previous container's last log lines, and the namespace's recent events.

## What the evidence means
- **Last termination reason `OOMKilled`, exit code 137:** that is the diagnosis. The container used more memory than its limit. Report the limit, the request and the current use. Don't leave the root cause open or wait on checks you can't run.
- A 403 on an unrelated resource type is not evidence for or against the OOM.
- A restart only resets the clock. The lasting fix is a change in Git (a higher limit, or the leak fixed); the `remediate` skill decides what to propose.
