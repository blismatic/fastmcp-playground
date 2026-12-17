import io
import json
import urllib.error

import pytest
from fastmcp.exceptions import ToolError

import loan_conversion


@pytest.fixture
def api(monkeypatch):
    """Replace the HTTP call; returns the list of requests that were sent."""
    sent = []

    def respond(result):
        def urlopen(request, timeout):
            sent.append(request)
            if isinstance(result, Exception):
                raise result
            return io.BytesIO(result)

        monkeypatch.setattr(loan_conversion.urllib.request, "urlopen", urlopen)
        return sent

    return respond


def http_error(code, body):
    return urllib.error.HTTPError(loan_conversion.CONVERT_URL, code, "error", {}, io.BytesIO(body))


def test_posts_the_loan_as_json_and_returns_the_knackly_json(api):
    sent = api(b'{"loanTerms": {"amount": 5}}')
    assert loan_conversion.convert_loan({"isTestFile": True}) == {"loanTerms": {"amount": 5}}
    assert sent[0].get_method() == "POST" and sent[0].full_url == loan_conversion.CONVERT_URL
    assert json.loads(sent[0].data) == {"isTestFile": True}
    assert sent[0].get_header("Content-type") == "application/json"


def test_rejected_input_reports_the_field_errors(api):
    api(http_error(400, b'{"title": "x", "traceId": "t", "errors": {"$.isTestFile": ["not a boolean"]}}'))
    with pytest.raises(ToolError, match=r"\$\.isTestFile.*not a boolean") as raised:
        loan_conversion.convert_loan({"isTestFile": "no"})
    assert "traceId" not in str(raised.value)


def test_server_error_does_not_leak_the_response_body(api):
    api(http_error(500, b"stack trace at Secret.Internal()"))
    with pytest.raises(ToolError, match="HTTP 500") as raised:
        loan_conversion.convert_loan({})
    assert "Secret" not in str(raised.value)


@pytest.mark.parametrize("failure", [urllib.error.URLError("dns"), TimeoutError(), b"<html>not json"])
def test_unreachable_or_unreadable_api_is_a_tool_error(api, failure):
    api(failure)
    with pytest.raises(ToolError, match="could not be reached"):
        loan_conversion.convert_loan({})
