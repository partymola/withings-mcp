"""Withings OAuth setup and token management.

Withings auth codes expire in 30 seconds, so the code exchange MUST happen
inside the HTTP callback handler, not after server shutdown.
"""

import contextlib
import html
import http.client
import json
import logging
import math
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from .config import (
    CONFIG_DIR,
    RUNS_FROM_UV_CACHE,
    WITHINGS_AUTH_URL,
    WITHINGS_CALLBACK_PORT,
    WITHINGS_CLIENT_PATH,
    WITHINGS_REDIRECT_URI,
    WITHINGS_SCOPES,
    WITHINGS_TOKEN_URL,
    WITHINGS_TOKENS_PATH,
    is_token,
    make_private_dir,
    token_expiry,
)
from .errors import WithingsError

logger = logging.getLogger(__name__)


# RFC 6749 defines the token endpoint's refusals as 400, with 401 for a bad
# client. 403 is deliberately absent: a WAF or bot-protection block returns it
# with no opinion about the grant.
_REFUSAL_CODES = frozenset({400, 401})

# In-body statuses that mean the credentials themselves were refused. Kept as
# an allow-list because the default has to be the other way round: grading a
# transient server condition as an auth failure tells the user to re-authorise,
# which rewrites a token file other hosts share, while the opposite mistake
# only under-advises. api.post takes the same view of an unknown status for a
# data request, defaulting it to WithingsAPIError. Tuples, not sets: the
# status comes from the response body and may be unhashable.
#
# The first is every status Withings' API reference calls "Authentication
# failed". 342 is a bad signature, so it judges a refresh and not a data request.
AUTHENTICATION_FAILED = (100, 101, 102, 200, 401)
_REFUSAL_STATUSES = (*AUTHENTICATION_FAILED, 342)

# "Invalid params" in the same reference. Not a refusal: a parameter this
# package got wrong is not repaired by signing in again.
_INVALID_PARAMS = range(501, 512)

# The lifetime Withings issues, for an answer that names none.
_DEFAULT_LIFETIME_SECONDS = 10800


class _CallbackServer(HTTPServer):
    """Refuse to share the port the authorisation code arrives on.

    Deliberate, and not what `HTTPServer` does by default: it asks for address
    reuse, which on Windows is what lets another process bind over this
    listener and take the code. Not asking is what closes it; the exclusive-use
    option is asked for as well. Why each half is there, and what it costs, is
    in docs/agents/auth.md. Pinned by TestTheCallbackPortIsNotShared, which
    drives this method's Windows branch on a POSIX runner.
    """

    allow_reuse_address = sys.platform != "win32"
    # SO_REUSEPORT is the POSIX-side version of the same hazard; nothing sets
    # this, and nothing should.
    allow_reuse_port = False

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class TokenRefused(WithingsError, RuntimeError):
    """The credentials are treated as unusable.

    Raised when the server refuses them and when the credential files cannot
    supply them.

    The only failure that warrants telling the user to re-authorise, which
    rewrites a token file other hosts may share.
    """


class RefreshNetworkError(WithingsError, RuntimeError):
    """Every failure to obtain a token that is not a TokenRefused.

    An unreachable server is one: it says nothing about whether the credentials
    are still good, and telling the user to re-authorise would rotate a token
    file another host may own. `status` is the code Withings answered with, an
    int, or None where there was none: then the network is the likely cause.
    `invalid_params` is whether Withings rejected what was sent, which includes
    the client id and secret, so the setup is worth checking.
    """

    def __init__(self, message, status=None, invalid_params=False):
        super().__init__(message)
        self.status = status
        self.invalid_params = invalid_params


# Tool calls run in worker threads. Without this, two can spend the same
# refresh token, which Withings rotates on use.
_token_lock = threading.Lock()

# A refreshed grant whose save failed: (the refresh token the file held when
# the save failed, the grant). Withings rotates the refresh token, so the
# file's may already be spent and this the only live copy. It is used only
# while the file still holds that token or cannot be read.
_unsaved = None


def _save_json(path, data):
    """Replace the file in one step, and never leave it readable in between.

    Written to a new file beside it, synced, and renamed over it: `os.replace`
    is atomic within a directory on POSIX, so a reader sees either the old
    file or the new one - a property of the filesystem, not of whatever syncs
    the directory to another host. mkstemp rather than a named sibling
    because it creates the file 0600 before anything is written and its name
    is unique, so concurrent writers cannot interleave through a shared path.
    A symlink is followed, so the file it points at is the one replaced. A
    kill between the write and the rename can still leave a temp file, at
    0600. Windows ignores the mode and governs access by inherited ACLs.
    """
    path = Path(os.path.realpath(path))
    make_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(data, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp, path)
    except BaseException:
        # Whatever stops the cleanup, the error to report is the one above.
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# Windows refuses to replace a file another process has open, and every
# server sharing the token file opens it on each request. Each read is brief,
# so a short wait clears it; anywhere else the refusal is a real permission
# fault and is raised at once.
_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_SECONDS = 0.05


def _replace(src, dst):
    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_BACKOFF_SECONDS * attempt)


def _load_json(path):
    """Read a credential file as a dict, or say why the credentials are unusable.

    Classified here rather than left to the caller: a file that is absent,
    unreadable or not a JSON object means there are no usable credentials, and
    re-authorising is the remedy. _save_json replaces the file in one step, so a reader
    cannot see a half-written file and mistake it for a malformed one.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError) as e:
        raise TokenRefused(f"{path.name} is missing or unreadable. Run: withings-mcp auth") from e
    if not isinstance(data, dict):
        raise TokenRefused(f"{path.name} is malformed. Run: withings-mcp auth")
    return data


def _exchange_code(code, client_id, client_secret):
    """Exchange auth code for tokens. Must complete within 30 seconds."""
    data = urlencode(
        {
            "action": "requesttoken",
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": WITHINGS_REDIRECT_URI,
        }
    ).encode()

    req = urllib.request.Request(WITHINGS_TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
    except (OSError, http.client.HTTPException, UnicodeDecodeError) as e:
        # Wider than URLError: the body read happens after urlopen returns, so
        # a stalled connection, a truncated response or an undecodable body all
        # arrive unwrapped and would otherwise escape into the callback handler
        # thread as a traceback.
        return None, f"Network error ({type(e).__name__})"

    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "Token exchange failed (unreadable response)"

    if not isinstance(body, dict):
        return None, "Token exchange failed (unexpected response shape)"

    if body.get("status") != 0:
        # Same rule as api.py: the status came from the response body, so only
        # a recognisable code is repeated back.
        status = body.get("status")
        if isinstance(status, int) and not isinstance(status, bool):
            return None, f"Token exchange failed (status {status})"
        return None, "Token exchange failed (unrecognised status)"

    payload = body.get("body")
    if not _carries_a_token(payload):
        return None, "Token exchange failed (unexpected response shape)"

    return payload, None


def _carries_a_token(payload):
    return isinstance(payload, dict) and (
        is_token(payload.get("access_token")) or is_token(payload.get("refresh_token"))
    )


def _expiry_after(expires_in):
    """When a token with this lifetime expires, or 0 if it is not a finite positive number.

    0 counts the token as already expired, so the next call refreshes.
    """
    if not isinstance(expires_in, (int, float)) or isinstance(expires_in, bool) or expires_in <= 0:
        return 0
    try:
        expires_at = time.time() + expires_in
    except OverflowError:
        return 0
    return expires_at if math.isfinite(expires_at) else 0


def _grant_from(answer, refresh_token):
    """What to save for a success answer, given the refresh token to keep where it has none.

    Only these fields, each checked here: nothing reads anything else in a reply.
    An access token that cannot be used is stored empty and expired, so a
    refresh token delivered with it still reaches the file. An unusable lifetime
    counts as already expired only where a refresh token can replace the grant;
    with none, expired means "run auth" on the very next call.
    """
    has_access_token = is_token(answer.get("access_token"))
    new_refresh = answer.get("refresh_token")
    kept_refresh = new_refresh if is_token(new_refresh) else refresh_token
    expires_at = _expiry_after(answer.get("expires_in", _DEFAULT_LIFETIME_SECONDS))
    if not expires_at and not kept_refresh:
        expires_at = _expiry_after(_DEFAULT_LIFETIME_SECONDS)
    return {
        "access_token": answer["access_token"] if has_access_token else "",
        "refresh_token": kept_refresh,
        "expires_at": expires_at if has_access_token else 0,
    }


def _usable(tokens):
    """Whether the stored access token can be sent, with the 5-minute buffer."""
    return is_token(tokens.get("access_token")) and time.time() < token_expiry(tokens) - 300


def _reread_tokens():
    """The token file as it is now, or None if it cannot be read."""
    try:
        return _load_json(WITHINGS_TOKENS_PATH)
    except TokenRefused:
        return None


def _replaced_by_a_later_grant(on_disk, tokens):
    """Whether `on_disk` is a grant saved since `tokens` was read, and usable.

    Usable is what decides; later guards a clock that steps back during the
    request, which would otherwise make the untouched file look new. Withings
    rotates the refresh token, so the one just issued is known to be live and
    another copy's usually is not: saving over that copy is what keeps it. An
    access token that could not be used is refreshed whatever its expiry says,
    so that expiry sets no baseline.
    """
    baseline = token_expiry(tokens) if is_token(tokens.get("access_token")) else 0
    return token_expiry(on_disk) > baseline and _usable(on_disk)


def _current_tokens():
    """The token file, or the grant held after a failed save while it still applies."""
    global _unsaved
    if _unsaved is not None:
        file_token, held = _unsaved
        on_disk = _reread_tokens()
        if on_disk is None or on_disk.get("refresh_token") == file_token:
            _save(held, file_token)
            return held
        _unsaved = None
    return _load_json(WITHINGS_TOKENS_PATH)


def _save(refreshed, file_token):
    """Save a refreshed grant, or hold it if the save fails.

    `file_token` is the refresh token the file holds, which is what a held
    grant is matched against on the next call.
    """
    global _unsaved
    try:
        _save_json(WITHINGS_TOKENS_PATH, refreshed)
    except OSError:
        # Once, when the grant starts being held: the retry runs on every call.
        if _unsaved is None:
            logger.warning("Could not save the refreshed token; holding it until a save succeeds")
        _unsaved = (file_token, refreshed)
    else:
        _unsaved = None


def _answer_refusal(tokens, file_token, cause, detail):
    """Return a token from a file replaced during the request, or raise.

    A refusal judges the refresh token sent and nothing else. A file holding a
    different one was replaced by `auth` or a concurrent refresh: its token is
    used if valid, and otherwise the next call refreshes from it.
    """
    global _unsaved
    on_disk = _reread_tokens()
    if on_disk is None:
        # Nothing to compare the refusal with. A held grant was the token
        # refused, so it goes, and the next call's read of the file decides.
        _unsaved = None
        logger.warning("Token refresh refused while the token file was unreadable")
        raise RefreshNetworkError("The token file could not be read.") from cause
    _unsaved = None
    if on_disk.get("refresh_token") not in (tokens.get("refresh_token"), file_token):
        if _usable(on_disk):
            logger.warning("Token refresh refused, but a later grant was saved meanwhile")
            return on_disk["access_token"]
        logger.warning("Token refresh refused while the token file was changing")
        raise RefreshNetworkError("The token file changed during the refresh.") from cause
    logger.error("Token refresh refused with %s", detail)
    raise TokenRefused("Token refresh failed. Run: withings-mcp auth") from cause


def _refresh_token() -> str:
    """Return a valid access token, refreshing if expired.

    Checks expiry with a 5-minute buffer. If expired, uses the refresh_token
    grant and saves the result, unless a later grant was saved meanwhile.

    The token file is read on every call and the client file on every refresh,
    and nothing is kept between calls: `withings-mcp auth` replaces them from
    another process while the server runs. The one exception is a grant whose
    save failed, held by `_current_tokens` while the file still holds the
    token it replaced.
    """
    global _unsaved
    tokens = _current_tokens()
    file_token = _unsaved[0] if _unsaved is not None else tokens.get("refresh_token")
    if _usable(tokens):
        return tokens["access_token"]

    if not is_token(tokens.get("refresh_token")):
        logger.error("Token expired and no refresh token. Run: withings-mcp auth")
        raise TokenRefused("Token expired and no refresh token. Run: withings-mcp auth")

    creds = _load_json(WITHINGS_CLIENT_PATH)
    data = urlencode(
        {
            "action": "requesttoken",
            "grant_type": "refresh_token",
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": tokens["refresh_token"],
        }
    ).encode()

    req = urllib.request.Request(WITHINGS_TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as e:
        # Checked before OSError, which it subclasses. Listed by what the code
        # says about the credentials rather than by range: RFC 6749 refuses a
        # bad grant with 400 and a bad client with 401, while 403, 408, 425 and
        # 429 are 4xx that carry no judgement at all. Answering a rate limit
        # with "re-authorise" turns a condition that clears itself into a
        # rotated token file.
        if e.code in _REFUSAL_CODES:
            return _answer_refusal(tokens, file_token, e, f"HTTP {e.code}")
        logger.error("Token refresh got HTTP %s from the server", e.code)
        raise RefreshNetworkError("Withings could not answer the refresh request.", e.code) from e
    except (OSError, http.client.HTTPException, UnicodeDecodeError) as e:
        # Wider than URLError on three counts: urlopen wraps only connect-phase
        # failures in it, so a read timeout or reset arrives bare; a truncated
        # or malformed response raises from http.client, which is not an
        # OSError at all; and a body that will not decode raises ValueError.
        logger.error("Token refresh could not reach the server")
        raise RefreshNetworkError("Could not reach Withings to refresh the token.") from e

    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as e:
        # A proxy or captive portal answering 200 with HTML is a network
        # condition, not a rejected credential.
        logger.error("Token refresh got a response that is not JSON")
        raise RefreshNetworkError("Withings returned an unreadable response.") from e

    if not isinstance(body, dict):
        # An intermediary that replaced the body says nothing about the
        # credentials, whether what it substituted parses as JSON or not.
        logger.error("Token refresh returned an unexpected response shape")
        raise RefreshNetworkError("Withings returned an unexpected response shape.")

    # Withings answers over HTTP 200 with the real outcome in the body, so this
    # is the live path and the HTTP codes above are the rare one.
    status = body.get("status")
    if status != 0:
        if status in _REFUSAL_STATUSES:
            return _answer_refusal(tokens, file_token, None, f"status {status}")
        # Same rule as api.py: the status came from the response body.
        if isinstance(status, int) and not isinstance(status, bool):
            logger.error("Token refresh returned status %s", status)
        else:
            logger.error("Token refresh returned an unrecognised status")
            status = None
        raise RefreshNetworkError(
            "Withings could not complete the refresh.", status, status in _INVALID_PARAMS
        )

    new_tokens = body.get("body")
    if not _carries_a_token(new_tokens):
        logger.error("Token refresh returned no token payload")
        raise RefreshNetworkError("Withings returned no token.")
    refreshed = _grant_from(new_tokens, tokens["refresh_token"])

    # A grant `auth` saved during the request is newer than this one, so it
    # wins. Anything else is saved over: this package's writes replace the
    # file in one step, so an unreadable one is gone or corrupt rather than
    # half-written by it.
    on_disk = _reread_tokens()
    if on_disk is not None and _replaced_by_a_later_grant(on_disk, tokens):
        logger.warning("A later grant was saved during the refresh; using it instead")
        _unsaved = None
        return on_disk["access_token"]

    # Keyed to what the file holds now, which may have changed during the
    # request: that is what the next call compares against.
    _save(refreshed, on_disk.get("refresh_token") if on_disk is not None else file_token)
    if not refreshed["access_token"]:
        logger.error("Token refresh returned a refresh token and no access token")
        raise RefreshNetworkError("Withings returned no token.")
    return refreshed["access_token"]


def refresh_token() -> str:
    """Return a valid access token, refreshing if expired.

    The boundary that classifies every way obtaining a token can fail. Only
    TokenRefused means the server or the credential files judged the credentials
    unusable; everything else becomes RefreshNetworkError, by construction rather
    than by listing the exception types that happen to occur. A list misses the
    type nobody thought of, such as the KeyError from a client file with no
    client_id. A missed type would escape api.post and go past run_sync's
    handlers, leaving no sync_log row.

    A bug inside the refresh therefore reports as a network failure rather
    than a refusal. That is the safe direction: it is still recorded and still
    visible, and it does not tell anyone to rotate a shared token file.
    """
    try:
        with _token_lock:
            return _refresh_token()
    except (TokenRefused, RefreshNetworkError):
        raise
    except Exception as e:
        logger.error("Token refresh failed: %s", type(e).__name__)
        raise RefreshNetworkError("Could not obtain a token from Withings.") from e


def _callback_page(message):
    """Build the page the OAuth callback returns.

    Escaped at the sink rather than at each caller: one of the four builds
    its message from a callback query parameter, and a fifth caller would
    otherwise have to remember.
    """
    return f"<html><body><h2>{html.escape(message)}</h2></body></html>"


def _save_or_exit(path, data, what):
    """Save for `setup_auth`, ending in a message rather than a traceback.

    The type, never the text: an OSError's message names this install's paths.
    """
    try:
        _save_json(path, data)
    except OSError as e:
        print(f"Error: the {what} could not be saved ({type(e).__name__}).", file=sys.stderr)
        sys.exit(1)


def setup_auth():
    """Interactive OAuth setup. Prompts for credentials, opens browser, exchanges code."""
    make_private_dir(CONFIG_DIR)

    creds = None
    if WITHINGS_CLIENT_PATH.exists():
        try:
            creds = _load_json(WITHINGS_CLIENT_PATH)
        except TokenRefused:
            # _load_json's advice is "run withings-mcp auth", which is what is
            # running. Say the thing that actually helps instead, and fall
            # through to the prompts rather than reading from the empty result.
            print(f"{WITHINGS_CLIENT_PATH} is unreadable; setting up from scratch.")

    if creds and not (is_token(creds.get("client_id")) and is_token(creds.get("client_secret"))):
        print(
            f"{WITHINGS_CLIENT_PATH} has no usable client id and secret; setting up from scratch."
        )
        creds = None

    if creds:
        print(f"Existing client_id: {creds['client_id'][:12]}...")
        resp = input("Re-use existing credentials? [Y/n] ").strip().lower()
        if resp in ("n", "no"):
            creds = None

    if not creds:
        print("Register an app at https://developer.withings.com/dashboard")
        print(f"Set callback URL to: {WITHINGS_REDIRECT_URI}")
        print(f"Set scopes to: {WITHINGS_SCOPES}")
        client_id = input("Client ID: ").strip()
        client_secret = input("Client secret: ").strip()
        if not client_id or not client_secret:
            print("Error: both client_id and client_secret required.", file=sys.stderr)
            sys.exit(1)
        creds = {"client_id": client_id, "client_secret": client_secret}
        _save_or_exit(WITHINGS_CLIENT_PATH, creds, "credentials")
        print("Credentials saved.")

    state = secrets.token_urlsafe(32)

    # Withings auth codes expire in 30 seconds. The code exchange MUST happen
    # inside the HTTP callback handler, not after the server shuts down.
    auth_result = {"tokens": None, "error": None}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            qs = parse_qs(urlparse(self.path).query)

            recv_state = qs.get("state", [None])[0]
            if recv_state != state:
                self._respond(400, "State mismatch - possible CSRF attack.")
                auth_result["error"] = "State mismatch"
                return

            code = qs.get("code", [None])[0]
            if not code:
                error = qs.get("error", ["unknown"])[0]
                self._respond(400, f"Error: {error}")
                auth_result["error"] = error
                return

            # Exchange immediately (30-second window)
            tokens, err = _exchange_code(code, creds["client_id"], creds["client_secret"])
            if err:
                self._respond(500, f"Token exchange failed: {err}")
                auth_result["error"] = err
            else:
                self._respond(200, "Authorised! You can close this tab.")
                auth_result["tokens"] = tokens

        def _respond(self, status_code, message):
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(_callback_page(message).encode())

        def log_message(self, format, *args):
            pass

    auth_url = (
        WITHINGS_AUTH_URL
        + "?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": creds["client_id"],
                "scope": WITHINGS_SCOPES,
                "redirect_uri": WITHINGS_REDIRECT_URI,
                "state": state,
            }
        )
    )

    # Bind before opening the browser: a busy port is a real failure, and sending
    # the user to an authorisation page whose redirect has nowhere to land wastes
    # the attempt.
    try:
        server = _CallbackServer(("localhost", WITHINGS_CALLBACK_PORT), CallbackHandler)
    except OSError:
        print(
            f"Port {WITHINGS_CALLBACK_PORT} is in use, so the callback cannot be received. "
            "It must match the callback URL registered with Withings and so cannot be "
            "changed. On Windows a socket from a recent `withings-mcp auth` may still be "
            "closing; retry once it has.",
            file=sys.stderr,
        )
        sys.exit(1)

    print("\nOpening browser for Withings auth...")
    print(f"If it doesn't open, visit:\n{auth_url}\n")
    webbrowser.open(auth_url)

    # Use a thread with timeout so we don't hang forever
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout=120)
    server.server_close()

    if auth_result["error"]:
        print(f"Authorisation failed: {auth_result['error']}", file=sys.stderr)
        sys.exit(1)

    if not auth_result["tokens"]:
        print("No response received. Timed out or denied.", file=sys.stderr)
        sys.exit(1)

    tokens = auth_result["tokens"]
    token_store = _grant_from(tokens, "")
    _save_or_exit(WITHINGS_TOKENS_PATH, token_store, "tokens")
    print("Tokens saved.")
    print("\nSetup complete. Register with Claude Code:")
    # Under uvx the interpreter sits in the uv cache, which a cache clean deletes.
    if RUNS_FROM_UV_CACHE:
        command = "uvx withings-mcp"
    else:
        command = sys.executable.replace("/bin/python", "/bin/withings-mcp")
    print(f"  claude mcp add -s user withings -- {command}")
