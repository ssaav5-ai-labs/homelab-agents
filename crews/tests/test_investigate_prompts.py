"""The investigator's lookup rules (playbook 10 step 6 drill 2): an alert without a
namespace label made the crew look in `default`, report "not found" with high
confidence, and an invented `continue` token broke an events query."""

from sre_crews import investigate

ALERT = {
    "labels": {
        "alertname": "ChaosLabPodNotReady",
        "pod": "podinfo-7bcbc5d6c7-5tgfb",
        "severity": "warning",
    },
    "annotations": {"summary": "a chaos-lab pod has not been Ready for 5 minutes"},
}


def crew():
    return investigate.build_crew(ALERT)


def test_investigator_searches_all_namespaces_before_not_found():
    c = crew()
    investigator, investigate_task = c.agents[1], c.tasks[1]
    for text in (investigator.backstory, investigate_task.description):
        assert "never assume `default`" in text
        assert "pods_list without a namespace" in text


def test_triager_finds_namespace_first_when_label_missing():
    assert "listing pods in all namespaces" in crew().tasks[0].description


def test_not_found_is_never_high_confidence():
    report = crew().tasks[2].description
    assert "'not found' is never high confidence" in report
    assert "confidence is low" in report


def test_no_continue_tokens():
    backstory = crew().agents[1].backstory
    assert "Never pass `continue`" in backstory
    assert "involvedObject.name=<pod>" in backstory


def test_alert_stays_data():
    assert '"alertname": "ChaosLabPodNotReady"' in crew().tasks[0].description
