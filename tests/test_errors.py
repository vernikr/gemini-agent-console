import pytest

from gemini_agent_console.errors import describe_error


class APIError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def test_storage_quota_has_specific_reason_and_recovery_without_raw_payload():
    error = describe_error(APIError(429, "Project environment storage quota exceeded. SECRET"))
    assert error.rejected
    assert error.http_code == 429
    assert "storage" in error.reason.lower()
    assert "/use" in error.guidance
    assert "SECRET" not in error.display()


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429])
def test_definite_rejection_is_distinguished_from_ambiguous_errors(code):
    error = describe_error(APIError(code, "prompt echo SECRET https://user:pass@example.org"))
    assert error.rejected
    assert str(code) in error.display()
    assert "SECRET" not in error.display()
    assert "user:pass" not in error.display()


@pytest.mark.parametrize("exception", [TimeoutError("SECRET"), APIError(503, "SECRET")])
def test_timeout_and_server_failure_remain_ambiguous(exception):
    error = describe_error(exception)
    assert not error.rejected
    assert "SECRET" not in error.display()
