"""Calls the open Lightning Docs translation API, which turns loan data into Knackly JSON."""

import json
import logging
import urllib.error
import urllib.request

from fastmcp.exceptions import ToolError

logger = logging.getLogger(__name__)

CONVERT_URL = "https://api.lightningdocs.ai/api/JsonConversion/Convert?version=0.0.1"
CONVERT_TIMEOUT_SECONDS = 30
MAX_ERROR_BODY_BYTES = 4000


def convert_loan(loan: dict) -> dict:
    """Return the Knackly JSON for `loan`. Raises ToolError with the API's own field errors on bad input."""
    request = urllib.request.Request(
        CONVERT_URL,
        data=json.dumps(loan).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=CONVERT_TIMEOUT_SECONDS) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
        if exc.code == 400:
            # The 400 body names each bad field and why, which is what the model needs to fix the input.
            try:
                body = json.dumps(json.loads(body)["errors"])
            except (ValueError, KeyError, TypeError):
                pass
            raise ToolError(f"The conversion API rejected the loan data. Fix these fields and try again: {body}") from None
        logger.error("Conversion API returned HTTP %s: %s", exc.code, body)
        raise ToolError(f"The conversion API failed (HTTP {exc.code}). Try again shortly.") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.error("Conversion API call failed: %s", exc)
        raise ToolError("The conversion API could not be reached or returned an unreadable response. Try again shortly.") from None
