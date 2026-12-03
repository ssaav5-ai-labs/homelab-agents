# sre-crews

Two CrewAI crews behind an MCP server that Hermes calls:

- `investigate_alert` — triager → investigator → scribe, produces a short diagnosis report.
- `weekly_capacity_report` — one analyst, proposes right-sizing.

Both are read-only. See the handbook's `reference-sre-crews.md` for details.

## Layout

- `src/sre_crews/` — the crews (`investigate.py`, `capacity.py`), their tools (`tools.py`), the MCP server (`server.py`), and the gateway LLM config (`llm.py`). `lab_actions.py` is a separate, destructive MCP server (`restart_workload`, and `reset_breaker`, which closes lab-remediate's breaker) with its own entry point, deployed as its own pod. `lab_remediate.py` (`python -m sre_crews.lab_remediate`) is the unattended remediation server of ADR-0040: `delete_pod`, `restart_workload`, `sync_app`, `cordon_node`, `uncordon_node` and `breaker_status` behind an allow-list, rate limits and a fail-closed circuit breaker, in `REMEDIATION_MODE` `off`, `shadow` (default) or `armed`.
- `tests/` — no model, no network.
- `Dockerfile` — built by CI into `ghcr.io/ssaav5-ai-labs/sre-crews`.

## Run the tests

```bash
uv sync --all-groups
uv run pytest
uv run ruff check
```
