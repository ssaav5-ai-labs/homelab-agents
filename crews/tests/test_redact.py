from sre_crews.redact import REDACTED, redact, redact_text


def test_secret_named_keys_are_dropped():
    out = redact({"token": "abc", "nested": {"api_key": "x", "name": "podinfo"}})
    assert out == {"token": REDACTED, "nested": {"api_key": REDACTED, "name": "podinfo"}}


def test_patterns_in_text():
    text = (
        "url postgres://user:hunter22@db:5432/x and Bearer abcdefghijkl1234 "
        "ghp_" + "a" * 36 + " sk-" + "b" * 24 + " password=s3cretvalue"
    )
    out = redact_text(text)
    for leaked in ("hunter22", "abcdefghijkl1234", "a" * 36, "b" * 24, "s3cretvalue"):
        assert leaked not in out
    assert "postgres://" in out and "password=" in out


def test_pem_private_key():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    assert redact_text(f"key: {pem}") == f"key: {REDACTED}"


def test_ordinary_text_untouched_and_limit():
    text = "podinfo-7bcbc5d6c7-5tgfb Readiness probe failed: HTTP probe failed with statuscode: 503"
    assert redact_text(text) == text
    assert redact_text("x" * 50, limit=10).startswith("x" * 10 + "…")


def test_lists_and_scalars():
    assert redact(["Bearer abcdefghijkl1234", 3, None]) == [REDACTED, 3, None]
