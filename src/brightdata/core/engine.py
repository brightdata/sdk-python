"""Async HTTP engine for Bright Data API operations."""

import asyncio
import json
import ssl
import warnings
from http import HTTPStatus
from typing import Any, Dict, Optional

import aiohttp

from .. import __version__
from ..exceptions import (
    APIError,
    AuthenticationError,
    NetworkError,
    RateLimitError,
    RequestTimeoutError,
    SSLError,
)
from ..utils.api_token import api_reason, auth_failure_message
from ..utils.http import diagnostic_response_headers, parse_retry_after
from ..utils.ssl_helpers import get_ssl_error_message, is_ssl_certificate_error

# Rate limiting support
try:
    from aiolimiter import AsyncLimiter

    HAS_RATE_LIMITER = True
except ImportError:
    HAS_RATE_LIMITER = False

# Suppress aiohttp ResourceWarnings for unclosed sessions
# We properly manage session lifecycle in context managers, but Python's
# resource tracking may still emit warnings during rapid create/destroy cycles
warnings.filterwarnings("ignore", category=ResourceWarning, message="unclosed.*<aiohttp")
warnings.filterwarnings("ignore", category=ResourceWarning, message="unclosed.*<ssl.SSLSocket")
# Suppress RuntimeWarning for coroutines not awaited in __del__ cleanup
# This happens because aiohttp's connector.close() is async in 3.x
warnings.filterwarnings(
    "ignore", category=RuntimeWarning, message="coroutine.*TCPConnector.close.*never awaited"
)


class AsyncEngine:
    """
    Async HTTP engine for all API operations.

    Manages aiohttp sessions and provides async HTTP methods for
    communicating with Bright Data APIs.
    """

    BASE_URL = "https://api.brightdata.com"

    # Default rate limiting: 10 requests per second
    DEFAULT_RATE_LIMIT = 10
    DEFAULT_RATE_PERIOD = 1.0

    def __init__(
        self,
        bearer_token: str,
        timeout: int = 30,
        rate_limit: Optional[float] = None,
        rate_period: float = 1.0,
        ssl_verify: bool = True,
        ssl_ca_cert: Optional[str] = None,
        auth_source: Optional[str] = None,
        token_origin: Optional[str] = None,
    ):
        """
        Initialize async engine.

        Args:
            bearer_token: Bright Data API bearer token.
            timeout: Request timeout in seconds.
            rate_limit: Maximum requests per rate_period (default: 10).
                       Set to None to disable rate limiting.
            rate_period: Time period in seconds for rate limit (default: 1.0).
            ssl_verify: Whether to verify SSL certificates (default: True).
                       Set to False for sandbox/proxy environments.
            ssl_ca_cert: Path to a custom CA certificate bundle file.
                        Use when behind a corporate proxy with its own CA.
            auth_source: How the bearer token was obtained ("param", "env",
                        "cli_credentials"). Reported in the User-Agent for
                        onboarding metrics; the token itself is never logged.
                        None (e.g. standalone scraper usage) omits the field.
            token_origin: Where the token came from, in words (e.g. "the
                        BRIGHTDATA_API_TOKEN environment variable"). Named in
                        the error when the API rejects the token.
        """
        self.bearer_token = bearer_token
        self._token_origin = token_origin
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None
        self._ssl_verify = ssl_verify
        self._ssl_ca_cert = ssl_ca_cert
        self._auth_source = auth_source

        # Store rate limit config (create limiter per event loop in __aenter__)
        if rate_limit is None:
            rate_limit = self.DEFAULT_RATE_LIMIT

        self._rate_limit = rate_limit
        self._rate_period = rate_period
        self._rate_limiter: Optional[AsyncLimiter] = None

    async def __aenter__(self):
        """Context manager entry - idempotent (safe to call multiple times)."""
        # If session already exists, don't create a new one
        # This handles nested context manager usage
        if self._session is not None:
            return self

        # Build SSL context
        if not self._ssl_verify:
            ssl_context = False  # Disable SSL verification entirely
        elif self._ssl_ca_cert:
            ssl_context = ssl.create_default_context(cafile=self._ssl_ca_cert)
        else:
            ssl_context = None  # Use default SSL verification

        # Create connector with force_close=True to ensure proper cleanup
        # This helps prevent "Unclosed connector" warnings
        connector = aiohttp.TCPConnector(
            limit=100, limit_per_host=30, force_close=True, ssl=ssl_context
        )

        # Create session with the connector
        user_agent = f"brightdata-sdk-python/{__version__}"
        if self._auth_source:
            user_agent += f" (auth={self._auth_source})"

        self._session = aiohttp.ClientSession(
            connector=connector,
            trust_env=True,
            timeout=self.timeout,
            headers={
                "Authorization": f"Bearer {self.bearer_token}",
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
        )

        # Create rate limiter for this event loop (avoids reuse across loops)
        if HAS_RATE_LIMITER and self._rate_limit > 0:
            self._rate_limiter = AsyncLimiter(
                max_rate=self._rate_limit, time_period=self._rate_period
            )
        else:
            self._rate_limiter = None

        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensures proper cleanup of resources."""
        if self._session:
            # Store reference before clearing
            session = self._session
            self._session = None

            # Close the session - this will also close the connector
            await session.close()

            # Wait for underlying connections to close
            # This is necessary to prevent "Unclosed client session" warnings
            await asyncio.sleep(0.1)

        # Clear rate limiter
        self._rate_limiter = None

    def __del__(self):
        """Cleanup on garbage collection."""
        # If session wasn't properly closed (shouldn't happen with proper usage),
        # try to clean up to avoid warnings
        if hasattr(self, "_session") and self._session:
            try:
                if not self._session.closed:
                    # In newer aiohttp versions, connector.close() is async.
                    # We can't await in __del__, so we need to handle this carefully.
                    # The best we can do is mark the session as needing cleanup
                    # and suppress the warning since proper cleanup should happen
                    # in __aexit__.
                    connector = getattr(self._session, "_connector", None)
                    if connector and not connector.closed:
                        # For aiohttp 3.x, close() returns a coroutine
                        # We need to check if it's a coroutine and handle accordingly
                        close_result = connector.close()
                        if asyncio.iscoroutine(close_result):
                            # Can't await here - just close the coroutine to prevent warning
                            close_result.close()
            except Exception:
                # Silently ignore any errors during __del__
                pass

    def request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        preserve_error_response: bool = False,
        allow_redirects: bool = True,
    ):
        """
        Make an async HTTP request.

        Returns a context manager that applies rate limiting and error handling.

        Args:
            method: HTTP method (GET, POST, etc.).
            endpoint: API endpoint (relative to BASE_URL).
            json_data: Optional JSON payload.
            params: Optional query parameters.
            headers: Optional additional headers.
            preserve_error_response: Retain parsed error JSON, request ID, and
                selected response headers in addition to the bounded raw body.
            allow_redirects: Follow HTTP redirects. Disable for operations that
                must make at most one upstream request.

        Returns:
            Context manager for aiohttp ClientResponse (use with async with).

        Raises:
            RuntimeError: If engine not used as context manager.
            AuthenticationError: If authentication fails.
            APIError: If API request fails.
            NetworkError: If network error occurs.
            TimeoutError: If request times out.
        """
        if not self._session:
            raise RuntimeError("Engine must be used as async context manager")

        url = f"{self.BASE_URL}{endpoint}"
        request_headers = dict(self._session.headers)
        if headers:
            request_headers.update(headers)

        # Return context manager (rate limiting applied inside)
        return self._make_request(
            method=method,
            url=url,
            json_data=json_data,
            params=params,
            headers=request_headers,
            rate_limiter=self._rate_limiter,
            preserve_error_response=preserve_error_response,
            allow_redirects=allow_redirects,
        )

    def post(
        self,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        preserve_error_response: bool = False,
        allow_redirects: bool = True,
    ):
        """Make POST request. Returns context manager."""
        return self.request(
            "POST",
            endpoint,
            json_data=json_data,
            params=params,
            headers=headers,
            preserve_error_response=preserve_error_response,
            allow_redirects=allow_redirects,
        )

    def get(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ):
        """Make GET request. Returns context manager."""
        return self.request("GET", endpoint, params=params, headers=headers)

    def delete(
        self,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ):
        """Make DELETE request. Returns context manager."""
        return self.request("DELETE", endpoint, json_data=json_data, params=params, headers=headers)

    def post_to_url(
        self,
        url: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
    ):
        """
        Make POST request to arbitrary URL.

        Public method for posting to URLs outside the standard BASE_URL endpoint.
        Used by scrapers and services that need to call external URLs.

        Args:
            url: Full URL to post to
            json_data: Optional JSON payload
            params: Optional query parameters
            headers: Optional additional headers
            timeout: Optional timeout override

        Returns:
            aiohttp ClientResponse context manager (use with async with)

        Raises:
            RuntimeError: If engine not used as context manager
            AuthenticationError: If authentication fails
            APIError: If API request fails
            NetworkError: If network error occurs
            TimeoutError: If request times out
        """
        if not self._session:
            raise RuntimeError("Engine must be used as async context manager")

        request_headers = dict(self._session.headers)
        if headers:
            request_headers.update(headers)

        # Return context manager that applies rate limiting
        return self._make_request(
            method="POST",
            url=url,
            json_data=json_data,
            params=params,
            headers=request_headers,
            timeout=timeout,
            rate_limiter=self._rate_limiter,
        )

    def get_from_url(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
    ):
        """
        Make GET request to arbitrary URL.

        Public method for getting from URLs outside the standard BASE_URL endpoint.
        Used by scrapers and services that need to call external URLs.

        Args:
            url: Full URL to get from
            params: Optional query parameters
            headers: Optional additional headers
            timeout: Optional timeout override

        Returns:
            aiohttp ClientResponse context manager (use with async with)

        Raises:
            RuntimeError: If engine not used as context manager
            AuthenticationError: If authentication fails
            APIError: If API request fails
            NetworkError: If network error occurs
            TimeoutError: If request times out
        """
        if not self._session:
            raise RuntimeError("Engine must be used as async context manager")

        request_headers = dict(self._session.headers)
        if headers:
            request_headers.update(headers)

        # Return context manager that applies rate limiting
        return self._make_request(
            method="GET",
            url=url,
            params=params,
            headers=request_headers,
            timeout=timeout,
            rate_limiter=self._rate_limiter,
        )

    def _make_request(
        self,
        method: str,
        url: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        rate_limiter: Optional[Any] = None,
        preserve_error_response: bool = False,
        *,
        allow_redirects: bool = True,
    ):
        """
        Internal method to make HTTP request with error handling.

        Args:
            method: HTTP method
            url: Full URL
            json_data: Optional JSON payload
            params: Optional query parameters
            headers: Request headers
            timeout: Optional timeout override
            rate_limiter: Optional rate limiter to apply
            preserve_error_response: Retain structured error context when opted in
            allow_redirects: Whether the HTTP client may follow redirects

        Returns:
            Context manager for aiohttp ClientResponse

        Raises:
            AuthenticationError: If authentication fails
            APIError: If API request fails
            NetworkError: If network error occurs
            TimeoutError: If request times out
        """
        request_timeout = timeout or self.timeout
        bearer_token = self.bearer_token
        token_origin = self._token_origin

        # Return context manager that handles errors and rate limiting when entered
        class ResponseContextManager:
            def __init__(
                self, session, method, url, json_data, params, headers, timeout, rate_limiter
            ):
                self._session = session
                self._method = method
                self._url = url
                self._json_data = json_data
                self._params = params
                self._headers = headers
                self._timeout = timeout
                self._rate_limiter = rate_limiter
                self._response = None

            async def __aenter__(self):
                # Apply rate limiting if enabled
                if self._rate_limiter:
                    await self._rate_limiter.acquire()

                try:
                    self._response = await self._session.request(
                        method=self._method,
                        url=self._url,
                        json=self._json_data,
                        params=self._params,
                        headers=self._headers,
                        timeout=self._timeout,
                        allow_redirects=allow_redirects,
                    )
                    status = self._response.status

                    # 202 MUST pass through. It is a success for
                    # scraper_studio.trigger_immediate, and elsewhere it means
                    # "ready but still building", which fetch_result turns into
                    # DataNotReadyError -- the SDK's only recovery path.
                    if status < 400 or status == HTTPStatus.ACCEPTED:
                        return self._response

                    body_error = None
                    if preserve_error_response:
                        try:
                            text = await self._response.text()
                        except UnicodeDecodeError as e:
                            # Keep the known HTTP classification even when an
                            # error message contains invalid text bytes.
                            text = e.object.decode(e.encoding, errors="replace")
                            body_error = e
                        except asyncio.TimeoutError:
                            raise
                        except (aiohttp.ClientError, OSError) as e:
                            # A broken error stream must not turn a known 429
                            # into a generic network error and lose Retry-After.
                            text = ""
                            body_error = e
                        finally:
                            # __aexit__ is not called when entry raises.
                            self._response.close()
                    else:
                        text = await self._response.text()
                        await self._response.release()

                    context = {
                        "status_code": status,
                        "url": self._url,
                        "method": self._method,
                        "raw": text,
                    }
                    if preserve_error_response:
                        # Extract identity while the complete body is still
                        # available; replacement-decoded text is diagnostic only.
                        error_data = None
                        if body_error is None:
                            try:
                                error_data = json.loads(text)
                            except (ValueError, RecursionError):
                                pass
                        req_id = error_data.get("req_id") if isinstance(error_data, dict) else None
                        context.update(
                            req_id=req_id,
                            response_json=error_data,
                            response_headers=diagnostic_response_headers(self._response.headers),
                        )
                    # A short body excerpt keeps a bare print(exc) useful; the
                    # full (bounded) body stays on .raw.
                    detail = " ".join(text.split())[:200]
                    suffix = f": {detail}" if detail else ""

                    if status == HTTPStatus.UNAUTHORIZED:
                        # The token was not accepted: say which one and why.
                        raise AuthenticationError(
                            auth_failure_message(
                                status, api_reason(text), bearer_token, token_origin
                            ),
                            **context,
                        ) from body_error

                    if status == HTTPStatus.FORBIDDEN:
                        # Not necessarily the token: an unknown zone also answers 403.
                        reason = api_reason(text)
                        raise AuthenticationError(
                            f"The API refused the request (HTTP {status})"
                            + (f": {reason}" if reason else ""),
                            **context,
                        ) from body_error

                    if status == HTTPStatus.TOO_MANY_REQUESTS:
                        # Keep generic retries disabled; callers can use
                        # Retry-After with their service's recovery policy.
                        raise RateLimitError(
                            f"Rate limited ({status}){suffix}",
                            retry_after=parse_retry_after(self._response.headers),
                            **context,
                        ) from body_error

                    # retryable resolves from status_code: 5xx yes, 4xx no.
                    raise APIError(
                        f"Request failed (HTTP {status}){suffix}", **context
                    ) from body_error
                except asyncio.TimeoutError as e:
                    # Must be caught before OSError — on Python 3.11+,
                    # TimeoutError is a subclass of OSError
                    message = f"Request timeout after {self._timeout.total} seconds"
                    if preserve_error_response:
                        response = self._response
                        headers = response.headers if response is not None else None
                        raise RequestTimeoutError(
                            message,
                            status_code=response.status if response is not None else None,
                            url=self._url,
                            method=self._method,
                            response_headers=diagnostic_response_headers(headers),
                            retry_after=parse_retry_after(headers),
                        ) from e
                    raise TimeoutError(message) from e
                except (aiohttp.ClientError, ssl.SSLError, OSError) as e:
                    # Check for SSL certificate errors first
                    # aiohttp wraps SSL errors in ClientConnectorError or ClientSSLError
                    # OSError can also be raised for SSL issues
                    if is_ssl_certificate_error(e):
                        error_message = get_ssl_error_message(e)
                        raise SSLError(error_message) from e
                    # Other network errors
                    raise NetworkError(f"Network error: {str(e)}") from e

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                if self._response:
                    self._response.close()

        return ResponseContextManager(
            self._session, method, url, json_data, params, headers, request_timeout, rate_limiter
        )
