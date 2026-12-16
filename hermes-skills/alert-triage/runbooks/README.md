# Alert runbooks

One runbook per alert rule, named `<alertname>.md` (ADR-0047). Hermes reads the
runbook for the alert that fired (see the alert-triage skill); the alert rule's
`runbook_url` annotation points humans at the same file.

Rules for a runbook:
- Describe **symptoms and read-only checks**, and what evidence means. Never name
  how a problem was caused or who caused it.
- A runbook never adds an action. Remediation comes only from the `remediate`
  skill and its `fault-signatures.yaml`.
- Keep each runbook to its own alert. Guidance that applies to every alert
  belongs in the alert-triage skill.
- Lessons for one alert change that alert's runbook, so the eval gate only
  replays that alert's episodes.
