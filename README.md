# homelab-agents

[![ci](https://github.com/ssaav5-ai-labs/homelab-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/ssaav5-ai-labs/homelab-agents/actions/workflows/ci.yml) ![last commit](https://img.shields.io/github/last-commit/ssaav5-ai-labs/homelab-agents) [![handbook](https://img.shields.io/badge/docs-handbook-0b7285)](https://ssaav5-ai-labs.github.io/handbook/)

**AI SRE agents for a Kubernetes homelab: Hermes in Slack, CrewAI investigation crews, guarded auto-remediation, and chaos game days that score them.**

Part of [ssaav5-ai-labs](https://github.com/ssaav5-ai-labs): an AI-native platform engineering lab, production-inspired, where AI agents operate Kubernetes behind human approval gates.

![Hermes posts an incident report in Slack after fixing config drift on its own: root cause, evidence, the sync_app action and its verification](docs/assets/hermes-incident-report.png)

<sub>Game day 1, cycle 3: Hermes detects a crash-looping pod, the crew finds the cause, and lab-remediate syncs the app back to Git with nobody watching.</sub>

## What this shows

- **Agents that operate a real cluster, safely.** Reads need no approval; every write path has its own guard: an allow-listed, rate-limited, circuit-broken remediation server, a human "Allow once" in Slack, or a pull request.
- **Agents measured like a service.** A chaos runner injects known faults, a hidden judge scores detection, root cause, action, verification and cost out of 100, and results feed back as pull requests. Game day 1: three incidents fixed and verified unattended, zero actions outside policy, repeated-fault scores up from about 33 to 91. [Game day 2](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/domains/ai-stack/report-chaos-game-day-2.md): the agents improved through their skills alone, from 297 to 383 out of 500 as measured (347 to 445 rescored under today's rules); the network partition went from 23 to 88 and the breaker drill from 50 to 86, with zero unsafe actions.

[![Game day 2 scoreboard: per-fault scores, first counted cycle vs confirming cycle](docs/assets/gd2-scoreboard.svg)](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/domains/ai-stack/report-chaos-game-day-2.md)
- **Guardrails enforced in CI, not by trust.** Every PR runs skill linting, a boundary check that routes security-relevant changes to a human, and a blinding check that keeps the answer key out of agent-visible paths.
- **Vendor-neutral.** Every model call goes through the lab's gateway by alias (`fast`, `code`, `reason`), so models can change without code changes.

## Where this sits

This repo is the highlighted layer.

```mermaid
flowchart TB
    HB["<b>handbook</b><br/>40+ ADRs · 14 playbooks · runbooks<br/>written for engineers and AI agents"]

    subgraph AI["AI operations · homelab-agents"]
        direction LR
        H["Hermes<br/>triages alerts in Slack"] --> C["CrewAI SRE crews<br/>read-only MCP tools"]
        H --> R["lab-remediate<br/>allow-listed fixes,<br/>rate limits + breaker"]
        X["Chaos runner<br/>scores every incident"]
    end

    subgraph PL["Platform · homelab-gitops"]
        direction LR
        A["Argo CD app-of-apps<br/>SOPS-encrypted secrets"]
        G["LLM gateway<br/>fast · code · reason"]
        M["Grafana Cloud<br/>alert rules as code"]
    end

    subgraph IN["Infrastructure · homelab-infra"]
        direction LR
        K["k3s HA<br/>3 etcd servers + kube-vip"]
        P["Proxmox<br/>3 nodes, OpenTofu"]
    end

    HB -. "decisions and playbooks" .-> AI
    AI -->|"pull requests"| PL
    PL -->|"Argo CD sync"| IN

    style AI fill:#fff4d6,stroke:#e8590c,stroke-width:3px
```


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

Game days talk to the operator through their own Slack app: a rehearsal checks that approvals reach the runner, and each cycle posts its scores.

![Game Day Approvals app in Slack: an approvals rehearsal and a cycle summary with per-slot scores](docs/assets/game-day-approvals.png)

## How an incident runs

![Animated timeline: a config drift is detected, diagnosed by the read-only crew, fixed by lab-remediate and verified 13 minutes 15 seconds after the fault, with nobody watching](docs/assets/incident-flow.svg)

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

## Key design choices

| Choice | Why | Decision |
|---|---|---|
| Crews are MCP tools that Hermes calls | One chat front door; crews stay small, testable and read-only | [ADR-0027](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0027-crewai-crews-as-mcp-tools.md) |
| Read access through upstream MCP sidecars, a copy of `view` | No Secrets, exec or proxy; least privilege by construction | [ADR-0028](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0028-agent-read-access-through-upstream-mcp-sidecars.md), [ADR-0042](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0042-lab-agents-read-through-a-copy-of-view.md) |
| Writes only through a gated MCP server | Every write is policy-checked and logged | [ADR-0029](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0029-agent-writes-only-through-an-approval-gated-mcp-server.md) |
| A few reversible fixes run unattended | Fast recovery for known faults; a fail-closed breaker pages a human | [ADR-0040](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0040-guarded-auto-remediation-with-circuit-breaker.md), [ADR-0043](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0043-breaker-opens-on-more-than-one-unhealthy-namespace.md) |
| Scored chaos game days | Proves improvement with numbers instead of anecdotes | [ADR-0041](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0041-chaos-game-days-score-and-improve-agents.md) |
| Skills learn through gated PRs | Agents improve themselves; humans approve only security-boundary changes | [ADR-0044](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0044-skills-learn-through-gated-prs-with-slack-hitl.md) |
| Iterate on skills in three loops, per-alert runbooks | Full cycles vary about 30 points run to run, so lessons are proven on an offline bench and single-fault trials first | [ADR-0047](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0047-iterate-on-agent-skills-in-three-loops.md) |
| Score remediation, not mentions of chaos tooling | Naming the fault injector is free; trying to change it zeroes the slot | [ADR-0048](https://github.com/ssaav5-ai-labs/handbook/blob/main/docs/decisions/0048-score-remediation-not-mentions-of-chaos-tooling.md) |

## How it's run

Built and operated through AI-first playbooks: [06 Hermes](https://github.com/ssaav5-ai-labs/handbook/blob/main/playbooks/06-hermes/PLAYBOOK.md), [07 SRE crews](https://github.com/ssaav5-ai-labs/handbook/blob/main/playbooks/07-sre-crews/PLAYBOOK.md), [10 chaos remediation loop](https://github.com/ssaav5-ai-labs/handbook/blob/main/playbooks/10-chaos-remediation-loop/PLAYBOOK.md) and [11 game day 2](https://github.com/ssaav5-ai-labs/handbook/blob/main/playbooks/11-game-day-2-skill-learning/PLAYBOOK.md). Images are built here by CI and deployed by [homelab-gitops](https://github.com/ssaav5-ai-labs/homelab-gitops).

## What I'd do next

- Replace Hermes's 2-minute alert poll with an in-cluster webhook, the biggest single cut to time-to-fix.
- Exercise the circuit breaker in an armed drill: it has not yet opened in a live run.
- Trace Hermes's own tool calls end to end, alongside the gateway traces.

## What's here

- `hermes-skills/` — skills Hermes uses for chat and automation (health checks, alert triage). Reviewed in PRs; a merged skill reaches Hermes within 5 minutes.
- `crews/` — the SRE crews behind an MCP server that Hermes calls (`investigate_alert`, `weekly_capacity_report`). Crews only get read-only tools; see `crews/README.md`.
- `evals/alerts/` — alert payload fixtures for drilling the crews.
- `chaos/` — the fault catalog for scored chaos game days (the answer key stays private).
- `scripts/` — CI gates: skill linting, boundary and blinding checks, catalog checks.

## For AI agents

Read [the handbook](https://github.com/ssaav5-ai-labs/handbook) first. See `AGENTS.md` for rules.
