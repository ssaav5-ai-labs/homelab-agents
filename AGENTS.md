# Instructions for AI agents

This repo holds agent skills, crews and MCP servers for the homelab. Hermes reads skills from here; nothing here is applied directly to the cluster.

## Read first
- The handbook: `/knowledge/handbook`
- The playbook protocol: `playbooks/RUNNING.md` in the handbook.
- Decisions: `docs/decisions/` in the handbook; open questions: `docs/open-questions/`.
- The playbook 07 run review (identifier-deny, cluster-write-guard and scratch-work rules).

## Rules
- Never commit secrets, tokens, real public IPs or hostnames. Use placeholders.
- Never push to `main`; open a PR.
- **Skills must be read-only by default.** A skill may tell an agent to propose a change, never to make one. The one exception is `remediate` (ADR-0040): it may call the policy-gated `lab_remediate` tools listed in its `fault-signatures.yaml`, nothing else.
- **Crews only get read tools.** The crews in `crews/` connect to upstream MCP servers (Kubernetes, Grafana) that run read-only; never add a write tool to a crew. Writes go through `lab-actions` (approval-gated) or, for the `remediate` skill only, `lab-remediate` (policy-gated, ADR-0040).
- If reality differs from the playbook, fix the run, then propose a playbook edit in the same PR.
- Scratch work goes in /tmp/agent/, never directly in /tmp.