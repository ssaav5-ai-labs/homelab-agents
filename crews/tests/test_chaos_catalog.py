"""CI gate for chaos/catalog.yaml: the blast radius is checked on every push.

The rules live in scripts/check-chaos-catalog.py (also runnable on its own);
this test runs them from the crews suite, which CI already runs.
"""

import importlib.util
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CATALOG = REPO / "chaos" / "catalog.yaml"


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_chaos_catalog", REPO / "scripts" / "check-chaos-catalog.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_catalog_respects_exclusions():
    catalog = yaml.safe_load(CATALOG.read_text())
    assert _checker().check(catalog) == []


def test_checker_catches_bad_entries():
    catalog = yaml.safe_load(CATALOG.read_text())
    assert _checker().self_test(catalog) == []


def test_cycle_shape_is_the_decided_one():
    cycles = yaml.safe_load(CATALOG.read_text())["cycles"]
    assert cycles["every"] == ["F2", "F3", "F8"]
    assert cycles["held_out"] == {"cycle": 3, "faults": ["F5"]}
    assert cycles["drill"] == {"cycle": 3, "faults": ["B1"]}
