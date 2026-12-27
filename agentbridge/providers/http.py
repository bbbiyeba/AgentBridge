"""Minimal stdlib-only JSON-over-HTTP helper shared by all providers."""

import http.client
import json
import math
import os
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# One call and up to two retries, waiting 0.5s and then 1s: what Anthropic's
# own SDK does by default, and integrations/http.py too.
MAX_ATTEMPTS = 3
FIRST_WAIT_SECONDS = 0.5
# With less than this part of the timeout left there's no point in another
# attempt: it would likely only be cut off, and the provider may bill for it.
MIN_TIME_LEFT = 0.25


class ProviderError(RuntimeError):
    """Raised when a provider HTTP call fails or returns something unexpected."""


def provider_timeout(default: float) -> float:
    """PROVIDER_TIMEOUT_SECONDS, if set, overrides every provider's default.
    Set it a little below your host's request limit (Vercel's function
    max duration, say) so a slow model reply fails with a clear "didn't
    respond" error instead of the platform killing the request mid-turn."""
    raw = os.environ.get("PROVIDER_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ProviderError(f"PROVIDER_TIMEOUT_SECONDS must be a number of seconds, got {raw!r}") from None
    if value <= 0:
        raise ProviderError("PROVIDER_TIMEOUT_SECONDS must be greater than 0")
    return value


def post_json(url: str, body: dict, headers: dict, timeout: float = 120, optional: str | None = None) -> dict:
    """POSTs `body` and returns the JSON reply. Rate limits (429), server
    errors (5xx, including Anthropic's 529 "overloaded") and dropped
    connections are retried. All attempts and the waits between them share
    one `timeout`. (As always with urllib, a reply that trickles in can take
    longer: it only limits the time without any data.)

    `optional` is a key of `body` that not every model or version supports.
    If the provider answers with a 400 that names it, the request is sent
    without it."""
    data = json.dumps(body).encode("utf-8")
    deadline = time.monotonic() + timeout
    time_left = timeout
    attempt = 1
    earlier = ""
    while True:
        try:
            # A new Request every time: behind a proxy urllib rewrites the
            # one it's given, and sending that again would skip the TLS
            # tunnel and show the API key to the proxy.
            req = urllib.request.Request(
                url, data=data, headers={"content-type": "application/json", **headers}, method="POST"
            )
        except ValueError as e:
            # e.g. OLLAMA_HOST set to "localhost:11434" without http://
            raise ProviderError(f"Invalid provider URL {url!r}: {e}") from e
        try:
            with urllib.request.urlopen(req, timeout=time_left) as resp:
                raw = resp.read()
            break
        except urllib.error.HTTPError as e:
            detail = _error_body(e)
            if e.code == 400 and optional in body and optional in detail and time.monotonic() < deadline:
                data = json.dumps({k: v for k, v in body.items() if k != optional}).encode("utf-8")
                optional = None
                earlier = f" (after a retry without an option it refused: {detail})"
                time_left = deadline - time.monotonic()
                continue
            cause, error = e, f"{url} returned HTTP {e.code}: {detail}"
            retry, retry_after = _retryable(e), _retry_after(e)
        except TimeoutError as e:
            # A slow generation that outlasts `timeout` raises a bare
            # TimeoutError, which URLError doesn't cover.
            raise ProviderError(f"{url} didn't respond within {timeout}s{earlier}") from e
        except (OSError, http.client.HTTPException) as e:
            # URLError (can't connect) plus connections dropped mid-response.
            reason = getattr(e, "reason", e)
            cause, error = e, f"Could not reach {url}: {reason}"
            retry, retry_after = _dropped(reason), 0
        except ValueError as e:
            if any(not value.isprintable() or not _fits_in_header(value) for value in headers.values()):
                # http.client's own message shows the header, which is the key.
                raise ProviderError("The API key has a line break or another character that can't be sent in it") from None
            raise ProviderError(f"Could not reach {url}: {e}") from None  # e.g. a host name with ".." in it

        wait = max(FIRST_WAIT_SECONDS * 2 ** (attempt - 1), retry_after)
        time_left = deadline - time.monotonic() - wait
        if not retry or attempt == MAX_ATTEMPTS or time_left < timeout * MIN_TIME_LEFT:
            if attempt > 1:
                error += f" (tried {attempt} times)"
            if retry and retry_after > 0:
                error += f" (it asks for a wait of {math.ceil(retry_after)}s before the next try)"
            raise ProviderError(error) from cause
        earlier = f" (attempt {attempt + 1}; the one before failed with: {error})"
        time.sleep(wait)
        attempt += 1
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ProviderError(f"{url} returned a response that isn't JSON: {raw[:300]!r}") from e


def _fits_in_header(value: str) -> bool:
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _error_body(e: urllib.error.HTTPError) -> str:
    try:
        return e.read().decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException) as read_error:
        return f"(couldn't read the error message: {read_error})"


def _retryable(e: urllib.error.HTTPError) -> bool:
    # Anthropic's docs: a server error marked x-should-retry: false will fail
    # again however often it's sent.
    return (e.code == 429 or e.code >= 500) and (e.headers or {}).get("x-should-retry") != "false"


def _retry_after(e: urllib.error.HTTPError) -> float:
    """The wait the server asked for, in seconds, or 0. The header holds
    either a number of seconds or a date."""
    value = (e.headers or {}).get("Retry-After", "")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return 0
    return seconds if math.isfinite(seconds) else 0


def _dropped(reason) -> bool:
    """True for a connection that was made and then lost. One that can't be
    made at all (nothing listening, unknown host) won't be fixed by trying
    again a second later."""
    lost = (ConnectionError, http.client.IncompleteRead, ssl.SSLEOFError, ssl.SSLZeroReturnError)
    return isinstance(reason, lost) and not isinstance(reason, ConnectionRefusedError)
