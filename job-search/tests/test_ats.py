from unittest.mock import patch

import pytest

from job_search.ats import AtsError, fetch_description


def test_linkedin_refused():
    result = fetch_description("https://www.linkedin.com/jobs/view/123")
    assert "LinkedIn" in result
    assert "can't be fetched" in result


def test_linkedin_subdomain_refused():
    result = fetch_description("https://linkedin.com/jobs/view/456")
    assert "LinkedIn" in result
    assert "can't be fetched" in result


def test_disallowed_host_raises():
    with pytest.raises(AtsError, match="not an allowed ATS API"):
        fetch_description("https://evil.com/api/job")


def test_allowed_host_greenhouse():
    with patch("job_search.ats.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {}
        mock_get.return_value.iter_content.return_value = [b'{"content": "test"}']
        mock_get.return_value.raise_for_status = lambda: None
        result = fetch_description("https://boards-api.greenhouse.io/v1/boards/test/jobs/1")
        assert "test" in result


def test_allowed_host_lever():
    with patch("job_search.ats.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {}
        mock_get.return_value.iter_content.return_value = [b'{"sections":[{"text":"lever job"}]}']
        mock_get.return_value.raise_for_status = lambda: None
        result = fetch_description("https://api.lever.co/v0/postings/test/1")
        assert "lever job" in result


def test_size_cap():
    with patch("job_search.ats.requests.get") as mock_get:
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {"content-length": "2000000"}
        mock_get.return_value.raise_for_status = lambda: None
        with pytest.raises(AtsError, match="too large"):
            fetch_description("https://boards-api.greenhouse.io/v1/boards/x/jobs/1")

def test_slug_candidates():
    from job_search.ats import _slug_candidates

    assert _slug_candidates("Stripe Ireland Ltd") == ["stripe"]
    assert _slug_candidates("Hugging Face") == ["huggingface", "hugging-face"]
    assert _slug_candidates("") == []


def test_title_similarity():
    from job_search.ats import title_similarity

    assert title_similarity("Head of Platform Engineering", "Head of Platform Engineering") == 1
    assert title_similarity("Head of Platform Engineering", "Sales Manager") == 0


def test_ad_lookup_greenhouse_match_and_cache(monkeypatch):
    from job_search import ats

    urls = []

    def fake_get_json(url):
        urls.append(url)
        if url.endswith("/boards/acme/jobs"):
            return {"jobs": [
                {"id": 1, "title": "Head of Platform Engineering",
                 "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"},
                {"id": 2, "title": "Account Executive", "absolute_url": "u2"},
            ]}
        if url.endswith("/boards/acme/jobs/1"):
            return {"content": "&lt;p&gt;Lead SRE&lt;/p&gt;"}
        return None

    monkeypatch.setattr(ats, "_get_json", fake_get_json)
    lookup = ats.AdLookup()
    ad, url = lookup.find("Acme", "Head of Platform Engineering")
    assert "Lead SRE" in ad and url.endswith("/jobs/1")
    assert lookup.find("Acme", "Chief Financial Officer") == ("", "")
    assert len(urls) == 2  # board list cached per company, one detail fetch
    assert not any("linkedin" in u for u in urls)


def test_ad_lookup_budget(monkeypatch):
    from job_search import ats

    calls = []
    monkeypatch.setattr(ats, "_get_json", lambda url: calls.append(url))
    lookup = ats.AdLookup(budget_s=0)
    assert lookup.exhausted
    assert lookup.find("Acme", "Head of SRE") == ("", "")
    assert calls == []


def test_ad_lookup_no_board(monkeypatch):
    from job_search import ats

    monkeypatch.setattr(ats, "_get_json", lambda url: None)
    assert ats.AdLookup().find("Nobody Co", "Director of SRE") == ("", "")
