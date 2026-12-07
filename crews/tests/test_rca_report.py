from dataclasses import replace

from rca_fixture import sample_history, sample_rca

from sre_crews.rca_report import Action, render_html, render_parts


def test_renders_a_complete_document():
    page = render_html(sample_rca(), sample_history())
    assert page.startswith("<!doctype html>")
    for section in (
        "Summary",
        "Timeline",
        "Signals",
        "Root cause",
        "Remediation",
        "Evidence",
        "What went well",
        "Follow-ups",
        "Incident and remediation patterns",
        "Appendix",
    ):
        assert section in page
    assert page.count("<svg") >= 5
    assert "6m 20s" in page  # time to detect
    assert "13m" in page  # time to recover


def test_untrusted_text_is_escaped_and_redacted():
    rca = replace(
        sample_rca(),
        summary="<script>alert(1)</script> token=hunter2hunter2",
        crew_report="Bearer abcdefghijklmnop1234",
    )
    page = render_html(rca)
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;" in page
    assert "hunter2hunter2" not in page
    assert "abcdefghijklmnop1234" not in page


def test_patterns_are_optional():
    _, _, body = render_parts(sample_rca(), [])
    assert "Incident and remediation patterns" not in body


def test_no_action_and_missing_times():
    rca = replace(
        sample_rca(), action=Action("none", "", "none"), resolved_at=None, signals=[], status="Open"
    )
    page = render_html(rca)
    assert "No action" in page
    assert "Open" in page
    assert "—" in page


def test_page_needs_no_external_scripts():
    page = render_html(sample_rca(), sample_history())
    assert "<script src" not in page
