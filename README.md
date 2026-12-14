# homelab-agents

Agent skills, crews, and MCP servers for the homelab. Read by Hermes on k3s through git-sync (every 5 minutes). Nothing here is applied directly to the cluster — the GitOps source of truth is [homelab-gitops](https://github.com/ssaav5-ai-labs/homelab-gitops).

## How the agents are governed

The agents can read almost everything and change almost nothing. Reads need no approval; every write path has its own guard.

```mermaid
flowchart TB
    subgraph READ["Read path: no approval needed"]
        direction LR
        K8S[("k3s cluster")] --> KMCP["kubernetes-mcp-server<br/>copy of 'view': no Secrets, exec or RBAC"]
        GRAF[("Grafana Cloud")] --> GMCP["mcp-grafana<br/>Viewer, writes disabled"]
        KMCP --> CREWS["CrewAI SRE crews<br/>read tools only"]
        GMCP --> CREWS
        CREWS -->|diagnosis| HERMES["Hermes"]
    end

    subgraph WRITE["Write paths: each one guarded"]
        REM["lab-remediate<br/>allow-listed, reversible actions<br/>rate limits + circuit breaker<br/>fails closed and pages a human"]
        ACT["lab-actions<br/>human 'Allow once' in Slack"]
        PR["Pull request to homelab-gitops<br/>CI checks + review"]
    end

    HERMES -->|"delete pod, restart, sync app"| REM
    HERMES -->|"other one-off actions"| ACT
    HERMES -->|"desired-state change"| PR
    REM --> K8S
    ACT --> K8S
    PR -->|"Argo CD sync"| K8S
```

- Read access: [ADR 0028](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0028-agent-read-access-through-upstream-mcp-sidecars.md), [ADR 0042](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0042-lab-agents-read-through-a-copy-of-view.md).
- Write paths: [ADR 0029](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0029-agent-writes-only-through-an-approval-gated-mcp-server.md), [ADR 0040](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0040-guarded-auto-remediation-with-circuit-breaker.md), [ADR 0038](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0038-claude-coordinates-changes-gitops-only-write-path.md).

## How an incident runs

Timings are from the best incident in [chaos game day 1](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/domains/ai-stack/report-chaos-game-day-1.md): a config-drift fault, fixed and verified with nobody watching.

```mermaid
sequenceDiagram
    autonumber
    participant F as Fault
    participant G as Grafana Cloud
    participant H as Hermes
    participant C as SRE crew
    participant R as lab-remediate
    participant S as Slack

    F->>G: Pod starts failing
    Note over F,G: first failing probe at +2m 22s
    G->>G: Alert rule's 5-minute "for:" window
    H->>G: Poll for firing alerts (every 2 min)
    Note over G,H: alert fires and is posted to Slack at +7m 22s
    H->>C: investigate_alert
    C->>C: Read cluster and telemetry (read-only)
    C-->>H: Root cause + confidence
    Note over H,C: crew runs +10m 20s to +12m 04s
    H->>H: Match a fault signature (or take no action)
    H->>R: sync_app (allow-listed, reversible)
    R->>R: Check policy, rate limit, circuit breaker
    R-->>H: Done (+13m 00s)
    H->>H: Verify app Synced and Healthy, all replicas Ready
    H->>S: Incident report: cause, action, evidence
    Note over H,S: verified fix at +13m 15s (agents: under 6 minutes)
```

Most of the 13 minutes is alerting delay, not agent time. The next speed-ups are tighter alert rules and replacing the poll with a webhook.

## What's here

- `hermes-skills/` — skills Hermes uses for chat and automation (health checks, alert triage). Reviewed in PRs; a merged skill reaches Hermes within 5 minutes.
- `crews/` — the SRE crews behind an MCP server that Hermes calls (`investigate_alert`, `weekly_capacity_report`). Crews only get read-only tools; see `crews/README.md`.
- `evals/alerts/` — alert payload fixtures for drilling the crews (step 9).

## For AI agents

Read [the handbook](https://github.com/ssaav5-ai-labs/handbook) first. See `AGENTS.md` for rules.
