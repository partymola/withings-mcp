"""Withings API client with automatic token refresh.

Withings API quirk: HTTP status is always 200. Errors are in the JSON
response body under the 'status' field (0 = success).
"""

import http.client
import json
import logging
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .auth import AUTHENTICATION_FAILED, RefreshNetworkError, TokenRefused, refresh_token
from .errors import WithingsError

logger = logging.getLogger(__name__)


class WithingsAuthError(WithingsError):
    """Token expired or invalid, re-auth needed."""


class WithingsRateLimitError(WithingsError):
    """Rate limited (status 601/602). Retry after delay."""


class WithingsAPIError(WithingsError):
    """General API error."""


def post(url: str, params: dict, retries: int = 2) -> dict:
    """Make an authenticated POST to the Withings API.

    Handles:
    - Automatic token refresh before each call (5-min buffer)
    - Status-in-body error detection (HTTP always returns 200)
    - A rejected token (401 among others): retry, which reads the token file again
    - 601/602: raise WithingsRateLimitError with recovery guidance
    - Other non-zero status: raise WithingsAPIError

    Returns the 'body' field from the response.
    """
    for attempt in range(retries):
        # refresh_token reports its failures with two classes of its own, which
        # run_sync does not classify, so they are translated here, at its only
        # call site. The messages are fixed, so nothing from the original
        # exception reaches the sync log.
        try:
            token = refresh_token()
        except TokenRefused as e:
            raise WithingsAuthError(
                "Could not obtain an access token. Run: withings-mcp auth"
            ) from e
        except RefreshNetworkError as e:
            # Not an auth failure: an unreachable server says nothing about the
            # credentials, and advising re-auth would rotate a token file
            # another host may own.
            status = e.status
            if e.invalid_params:
                raise WithingsAPIError(
                    f"Withings could not refresh the access token (status {status}). "
                    "Check the setup. Run: withings-mcp doctor"
                ) from e
            if status is not None:
                raise WithingsAPIError(
                    f"Withings could not refresh the access token (status {status})."
                ) from e
            raise WithingsAPIError("Network error. Check your connection.") from e

        data = urlencode(params).encode()
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "withings-mcp/0.1",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode()
        except (OSError, http.client.HTTPException, UnicodeDecodeError) as e:
            # Wider than URLError: a read timeout or reset arrives bare, a
            # truncated response raises from http.client (not an OSError at
            # all), and an undecodable body raises ValueError. Any of them
            # escaping here would leave run_sync with no log row.
            raise WithingsAPIError("Network error. Check your connection.") from e

        # Parsing is its own failure cause, not a transport one. An intermediary
        # answering 200 with HTML raises ValueError here. JSON of the wrong
        # shape would fail at the .get below, so it is refused before that.
        # Either one escaping run_sync would leave no log row, and doctor would
        # still read the last row written.
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError) as e:
            raise WithingsAPIError("Withings returned an unreadable response.") from e

        if not isinstance(body, dict):
            raise WithingsAPIError("Withings returned an unexpected response shape.")

        status = body.get("status")

        if status == 0:
            # The inner value gets the same guard as the envelope. An absent
            # or null body stays an empty result, which callers already handle;
            # anything else that is not an object would fail at the caller's
            # .get instead, past run_sync's handlers.
            payload = body.get("body")
            if payload is None:
                return {}
            if not isinstance(payload, dict):
                raise WithingsAPIError("Withings returned an unexpected response shape.")
            return payload

        if status in AUTHENTICATION_FAILED:
            # The retry reads the token file again, which picks up a token
            # another process saved since this one was read.
            logger.info("Token rejected, retrying with the token file as it is now")
            continue

        if status in (601, 602):
            raise WithingsRateLimitError(
                "Rate limited by Withings API. Retry in 60 seconds or reduce request frequency."
            )

        # Only a recognisable status code is repeated back: this message reaches
        # sync_log and the model, and the value came from the response body.
        if isinstance(status, int) and not isinstance(status, bool):
            raise WithingsAPIError(f"Withings API error (status {status}).")
        raise WithingsAPIError("Withings API error (unrecognised status).")

    raise WithingsAuthError("Authentication failed after retry. Run: withings-mcp auth")
