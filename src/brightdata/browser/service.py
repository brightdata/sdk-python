"""Browser API service — builds CDP WebSocket URLs for Playwright/Puppeteer."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Dict, Optional
from urllib.parse import quote

from ..exceptions import APIError, AuthenticationError, ValidationError, ZoneError

if TYPE_CHECKING:
    from ..core.engine import AsyncEngine

ZONES_PAGE = "https://brightdata.com/cp/zones"

# Kept as they are in the URL's username and password, besides letters, digits and
# "-._~": the URL standard allows them there. Everything else is percent-encoded.
_USERINFO_SAFE = "!$&'()*+,"

NO_CREDENTIALS_MESSAGE = (
    "Browser API credentials not provided. "
    "Pass browser_username and browser_password to the client, or set "
    "BRIGHTDATA_BROWSERAPI_USERNAME and BRIGHTDATA_BROWSERAPI_PASSWORD "
    "environment variables. "
    f"Find credentials at: {ZONES_PAGE}\n"
    "Or let the SDK look them up with your API token: "
    'await client.browser.resolve_connect_url(zone="<zone>")'
)


class BrowserService:
    """
    Builds CDP WebSocket connection URLs for Bright Data's Browser API.

    Browser API provides cloud-hosted Chrome instances connected via the
    Chrome DevTools Protocol (CDP). The SDK builds the connection URL;
    you connect with Playwright, Puppeteer, or Selenium yourself.

    Two ways to get the URL:

    - ``resolve_connect_url(zone)`` looks the zone's credentials up with your
      API token. Nothing else to configure.
    - ``get_connect_url()`` uses the ``browser_username`` / ``browser_password``
      given to the client (or the ``BRIGHTDATA_BROWSERAPI_USERNAME`` /
      ``BRIGHTDATA_BROWSERAPI_PASSWORD`` environment variables). No network call.

    Either URL contains the zone password. Treat it as a secret; do not log it.

    Example:
        >>> async with BrightDataClient() as client:  # API token only
        ...     url = await client.browser.resolve_connect_url(zone="my_browser_zone")
        >>>
        >>> # Or with explicit credentials (no network call):
        >>> client = BrightDataClient(
        ...     browser_username="brd-customer-<id>-zone-<zone>",
        ...     browser_password="<password>",
        ... )
        >>> url = client.browser.get_connect_url()
        >>>
        >>> # Connect with Playwright:
        >>> from playwright.async_api import async_playwright
        >>> async with async_playwright() as pw:
        ...     browser = await pw.chromium.connect_over_cdp(url)
        ...     page = await browser.new_page()
        ...     await page.goto("https://example.com")
        ...     html = await page.content()
        ...     await browser.close()
    """

    DEFAULT_HOST = "brd.superproxy.io"
    DEFAULT_PORT = 9222

    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        engine: Optional["AsyncEngine"] = None,
    ):
        self._username = username
        self._password = password
        self._host = host
        self._port = port
        self._engine = engine
        # Looked-up credentials, kept for the life of the client.
        self._customer: Optional[str] = None
        self._zone_passwords: Dict[str, str] = {}

    def get_connect_url(self, country: Optional[str] = None) -> str:
        """
        Return the CDP WebSocket URL for connecting to a remote browser.

        Uses the credentials given to the client. Makes no network call.
        To build the URL from your API token alone, use ``resolve_connect_url()``.

        Args:
            country: Optional 2-letter country code for geo-targeting
                     (e.g., "us", "gb", "de"). Appended to the username
                     as ``-country-{code}`` per Bright Data's format.

        Returns:
            WebSocket URL like
            ``wss://brd-customer-abc-zone-mybrowser:pass@brd.superproxy.io:9222``

        Raises:
            ValidationError: If no browser credentials were given to the client.
        """
        if not self._username or not self._password:
            raise ValidationError(NO_CREDENTIALS_MESSAGE)
        return self._build_url(self._username, self._password, country)

    async def resolve_connect_url(self, zone: str, country: Optional[str] = None) -> str:
        """
        Look up a zone's credentials with the API token and return the CDP URL.

        Needs only the API token: the SDK reads the account's customer id and
        the zone's password from the Bright Data API, then builds the same URL
        ``get_connect_url()`` returns. The client must be open (``async with``).

        The lookup takes two requests the first time. Results are cached for
        the life of the client, so later calls make none; create a new client
        after rotating a zone password.

        Args:
            zone: Name of your Browser API zone (see https://brightdata.com/cp/zones).
            country: Optional 2-letter country code for geo-targeting
                     (e.g., "us", "gb", "de").

        Returns:
            WebSocket URL like
            ``wss://brd-customer-abc-zone-mybrowser:pass@brd.superproxy.io:9222``.
            It contains the zone password: treat it as a secret, do not log it.

        Raises:
            ValidationError: If ``zone`` is empty.
            ZoneError: If the zone does not exist. The message lists the
                       account's Browser API zones.
            AuthenticationError: If the API rejects the token (401), or the
                                 token may not read the zone's credentials
                                 (403). In the second case explicit
                                 ``browser_username`` / ``browser_password``
                                 remain an alternative.
            APIError: If the API request fails for another reason.

        Example:
            >>> async with BrightDataClient() as client:
            ...     url = await client.browser.resolve_connect_url(
            ...         zone="my_browser_zone", country="us"
            ...     )
        """
        if not isinstance(zone, str) or not zone.strip():
            raise ValidationError(
                "zone is required: pass the name of your Browser API zone, "
                'e.g. resolve_connect_url(zone="my_browser_zone"). '
                f"Find zone names at: {ZONES_PAGE}"
            )
        if self._engine is None:
            raise ValidationError(
                "resolve_connect_url() needs the client's API connection. Call it as "
                "client.browser.resolve_connect_url(...) rather than on a BrowserService "
                "created directly."
            )

        try:
            customer = await self._lookup_customer()
            password = await self._lookup_zone_password(zone)
        except AuthenticationError as e:
            if e.status_code == HTTPStatus.UNAUTHORIZED:
                # The token itself was rejected: that error already says so.
                raise
            raise AuthenticationError(
                "The API token was not allowed to look up Browser API credentials for zone "
                f"'{zone}' (HTTP {e.status_code}). Check the token and its permissions, or pass "
                "browser_username and browser_password to the client and use get_connect_url().",
                status_code=e.status_code,
                url=e.url,
                method=e.method,
                raw=e.raw,
            ) from e

        return self._build_url(f"brd-customer-{customer}-zone-{zone}", password, country)

    def _build_url(self, username: str, password: str, country: Optional[str]) -> str:
        if country:
            username = f"{username}-country-{country}"
        # Unencoded, a "/", "#" or "?" in the password ends the credentials early, and
        # a "%" is read as an escape: CDP clients decode the URL's credentials before
        # sending them (Playwright from 1.66, ws from 8.22, Python websockets 17.4).
        # Letters and digits, which is what zone passwords are made of, are unchanged.
        username = quote(username, safe=_USERINFO_SAFE)
        password = quote(password, safe=_USERINFO_SAFE)
        return f"wss://{username}:{password}@{self._host}:{self._port}"

    async def _lookup_customer(self) -> str:
        if self._customer is None:
            async with self._engine.get("/status") as response:
                data = await response.json()
            customer = data.get("customer") if isinstance(data, dict) else None
            if not customer:
                raise APIError("Could not read the customer id from the account status response.")
            self._customer = customer
        return self._customer

    async def _lookup_zone_password(self, zone: str) -> str:
        if zone not in self._zone_passwords:
            try:
                async with self._engine.get("/zone/passwords", params={"zone": zone}) as response:
                    data = await response.json()
            except APIError as e:
                if e.status_code != HTTPStatus.UNPROCESSABLE_ENTITY:
                    raise
                raise ZoneError(
                    await self._zone_not_found_message(zone),
                    status_code=e.status_code,
                    url=e.url,
                    method=e.method,
                    raw=e.raw,
                ) from e
            passwords = data.get("passwords") if isinstance(data, dict) else None
            if not passwords:
                raise ZoneError(
                    f"Zone '{zone}' returned no password. Check the zone at: {ZONES_PAGE}"
                )
            self._zone_passwords[zone] = passwords[0]
        return self._zone_passwords[zone]

    async def _zone_not_found_message(self, zone: str) -> str:
        message = f"Browser API zone '{zone}' was not found on this account."
        try:
            async with self._engine.get("/zone/get_active_zones") as response:
                zones = await response.json() or []
            names = [z["name"] for z in zones if z.get("type") == "browser_api" and z.get("name")]
        except Exception:
            # The listing is a courtesy. It must never mask or delay the zone error.
            names = None
        if names:
            message += f" Browser API zones on this account: {', '.join(names)}."
        elif names is not None:
            message += " This account has no Browser API zone."
        return f"{message} Create or check zones at: {ZONES_PAGE}"
