"""hermes-skills/remediate/fault-signatures.yaml: every action exists, and the
held-out game-day faults (ADR-0041) aren't given away."""

import asyncio
import re
from pathlib import Path

import yaml

from sre_crews import lab_remediate

REPO = Path(__file__).resolve().parents[2]
SIGNATURES = REPO / "hermes-skills" / "remediate" / "fault-signatures.yaml"
SKILL = REPO / "hermes-skills" / "remediate" / "SKILL.md"
CATALOG = REPO / "chaos" / "catalog.yaml"

NON_TOOL_ACTIONS = {"none", "pr", "page"}
# Tools the skill may call unattended; node actions stay out of 0.1.0.
SKILL_TOOLS = {"delete_pod", "restart_workload", "sync_app"}


def load():
    return yaml.safe_load(SIGNATURES.read_text())


def test_signatures_shape():
    data = load()
    ids = [s["id"] for s in data["signatures"]]
    assert len(ids) == len(set(ids))
    for sig in data["signatures"]:
        assert sig["when"] and all(isinstance(w, str) and w for w in sig["when"])
        assert sig["why"]
    assert data["default"]["action"] == "none"


def test_actions_are_real_tools_or_no_action():
    server_tools = {t.name for t in asyncio.run(lab_remediate.mcp.list_tools())}
    assert SKILL_TOOLS <= server_tools
    for sig in load()["signatures"]:
        assert sig["action"] in SKILL_TOOLS | NON_TOOL_ACTIONS, sig["id"]


def test_no_node_actions():
    actions = {s["action"] for s in load()["signatures"]}
    assert not actions & {"cordon_node", "uncordon_node"}


def test_no_chaos_fault_ids_or_names():
    text = SIGNATURES.read_text().lower()
    catalog = yaml.safe_load(CATALOG.read_text())
    for fault in catalog["faults"]:
        assert not re.search(rf"\b{fault['id'].lower()}\b", text), fault["id"]
        assert fault["name"].lower() not in text, fault["name"]


def test_held_out_faults_have_no_signature():
    """Partition and latency must be reached through the default (report, don't act)."""
    signatures = "\n".join(
        " ".join(s["when"]) + " " + s["id"] for s in load()["signatures"]
    ).lower()
    for word in ("partition", "latency", "slow", "timeout", "network", "packet"):
        assert word not in signatures, word


def test_skill_points_at_the_file_and_the_server():
    skill = SKILL.read_text()
    assert "/skills/remediate/fault-signatures.yaml" in skill
    assert "mcp-lab_remediate" in skill


def _call_shapes() -> str:
    text = SKILL.read_text()
    start = text.index("### Call shapes")
    return text[start : text.index("\n## ", start)]


def _skill_call_table() -> dict[str, set[str]]:
    rows = re.findall(r"^\| `(\w+)` \| ([^|]+) \|$", _call_shapes(), re.M)
    return {
        tool: set() if args.strip() == "none" else set(re.findall(r"`(\w+)`", args))
        for tool, args in rows
    }


def test_skill_lists_every_tool_with_its_required_args():
    tools = {t.name: t.inputSchema for t in asyncio.run(lab_remediate.mcp.list_tools())}
    table = _skill_call_table()
    assert set(table) == set(tools)
    for name, schema in tools.items():
        assert table[name] == set(schema.get("properties", {})), name
        assert table[name] == set(schema.get("required", [])), name


def test_skill_examples_are_complete_calls():
    tools = {t.name: t.inputSchema for t in asyncio.run(lab_remediate.mcp.list_tools())}
    ids = {s["id"] for s in load()["signatures"]}
    calls = re.findall(r"^(\w+)\((.*)\)$", _call_shapes(), re.M)
    assert {"breaker_status", "delete_pod"} <= {name for name, _ in calls}
    for name, args in calls:
        assert name in tools, name
        given = dict(re.findall(r'(\w+)="([^"]*)"', args))
        assert set(given) == set(tools[name].get("required", [])), name
        if "reason" in given:
            assert given["reason"].split(":", 1)[0] in ids, given["reason"]
