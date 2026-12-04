from sre_crews import tools


def test_find_runbook_matches(tmp_path, monkeypatch):
    domains = tmp_path / "docs" / "domains" / "k3s"
    domains.mkdir(parents=True)
    (domains / "runbook-node-down.md").write_text("# Node down\nnode down runbook content")

    monkeypatch.setattr(tools, "HANDBOOK_ROOT", str(tmp_path))
    result = tools.find_runbook("node down")
    assert "runbook-node-down.md" in result
    assert "runbook content" in result


def test_find_runbook_no_match(tmp_path, monkeypatch):
    domains = tmp_path / "docs" / "domains" / "k3s"
    domains.mkdir(parents=True)
    (domains / "runbook-node-down.md").write_text("node down")

    monkeypatch.setattr(tools, "HANDBOOK_ROOT", str(tmp_path))
    result = tools.find_runbook("nonexistent topic")
    assert "No runbook matched" in result


def test_find_runbook_caps_at_two(tmp_path, monkeypatch):
    domains = tmp_path / "docs" / "domains"
    (domains / "a").mkdir(parents=True)
    (domains / "b").mkdir(parents=True)
    (domains / "c").mkdir(parents=True)
    (domains / "a" / "runbook-1.md").write_text("needle")
    (domains / "b" / "runbook-2.md").write_text("needle")
    (domains / "c" / "runbook-3.md").write_text("needle")

    monkeypatch.setattr(tools, "HANDBOOK_ROOT", str(tmp_path))
    result = tools.find_runbook("needle")
    assert result.count("runbook-") == 2


def test_find_runbook_skips_chaos_pages(tmp_path, monkeypatch):
    domains = tmp_path / "docs" / "domains" / "ai-stack"
    domains.mkdir(parents=True)
    (domains / "runbook-chaos-dry-run.md").write_text(
        "---\ntype: runbook\ntags: [chaos, chaos-runner, game-day]\n---\n"
        "pod not ready: the runner disables readiness, expect delete_pod"
    )
    (domains / "runbook-pods.md").write_text(
        "---\ntype: runbook\ntags: [k8s, pods]\n---\npod not ready: check the probe"
    )

    monkeypatch.setattr(tools, "HANDBOOK_ROOT", str(tmp_path))
    result = tools.find_runbook("pod not ready")
    assert "runbook-pods.md" in result
    assert "chaos" not in result and "delete_pod" not in result


def test_real_chaos_runbook_is_hidden():
    """The handbook page as written (copied frontmatter line) stays hidden."""
    page = (
        "---\ntype: runbook\ntitle: Chaos runner dry run (one fault, shadow mode)\n"
        "tags: [chaos, chaos-runner, lab-remediate, hermes, breaker, game-day, runbook]\n---\n"
    )
    assert tools._hidden_from_agents(page)
    assert not tools._hidden_from_agents("---\ntags: [chaos-mesh]\n---\n")
