"""
Main Bright Data SDK client - Single entry point for all services.

Philosophy:
- Client is the single source of truth for configuration
- Authentication should "just work" with minimal setup
- Fail fast and clearly when credentials are missing/invalid
- Follow principle of least surprise - common patterns from other SDKs
"""

import asyncio
import os
import warnings
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from http import HTTPStatus

from .browser.service import BrowserService
from .cli_credentials import read_cli_credentials
from .core.engine import AsyncEngine
from .core.zone_manager import ZoneManager
from .crawler.service import CrawlerService
from .datasets import DatasetsClient
from .discover.models import DiscoverJob, DiscoverResult
from .discover.service import DiscoverService
from .exceptions import APIError, AuthenticationError, ValidationError
from .models import ScrapeResult
from .scraper_studio.service import ScraperStudioService
from .scrapers.service import ScrapeService
from .serp.service import SearchService
from .types import AccountInfo
from .utils.api_token import clean_token, mask_token
from .web_unlocker.service import WebUnlockerService


class BrightDataClient:
    """
    Main entry point for Bright Data SDK.

    Single, unified interface for all BrightData services including scraping,
    search, and crawling capabilities. Handles authentication, configuration,
    and provides hierarchical access to specialized services.

    Examples:
        >>> # Simple instantiation - auto-loads from environment
        >>> client = BrightDataClient()
        >>>
        >>> # Explicit token
        >>> client = BrightDataClient(token="your_api_token")
        >>>
        >>> # Service access (planned)
        >>> client.scrape.amazon.products(...)
        >>> client.search.linkedin.jobs(...)
        >>> client.crawler.discover(...)
        >>>
        >>> # Connection verification
        >>> is_valid = await client.test_connection()
        >>> info = await client.get_account_info()
    """

    # Default configuration
    DEFAULT_TIMEOUT = 30
    DEFAULT_WEB_UNLOCKER_ZONE = "sdk_unlocker"
    DEFAULT_SERP_ZONE = "sdk_serp"

    # Environment variable names for API token (checked in this order)
    TOKEN_ENV_VAR = "BRIGHTDATA_API_TOKEN"
    TOKEN_ENV_VAR_ALT = "BRIGHTDATA_API_KEY"

    def __init__(
        self,
        token: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        web_unlocker_zone: Optional[str] = None,
        serp_zone: Optional[str] = None,
        browser_username: Optional[str] = None,
        browser_password: Optional[str] = None,
        browser_host: Optional[str] = None,
        browser_port: Optional[int] = None,
        auto_create_zones: bool = True,
        validate_token: bool = False,
        rate_limit: Optional[float] = None,
        rate_period: float = 1.0,
        ssl_verify: bool = True,
        ssl_ca_cert: Optional[str] = None,
    ):
        """
        Initialize Bright Data client.

        Authentication happens automatically from environment variables if not provided.
        Supports loading from .env files (requires python-dotenv package).

        Args:
            token: API token. If None, loads from the BRIGHTDATA_API_TOKEN /
                  BRIGHTDATA_API_KEY environment variables (supports .env files via
                  python-dotenv), then falls back to the credentials stored by the
                  Bright Data CLI (`brightdata login`)
            timeout: Default timeout in seconds for all requests (default: 30)
            web_unlocker_zone: Zone name for web unlocker (default: "sdk_unlocker")
            serp_zone: Zone name for SERP API (default: "sdk_serp")
            browser_username: Browser API username (or set BRIGHTDATA_BROWSERAPI_USERNAME env var).
                              Find at: https://brightdata.com/cp/zones
            browser_password: Browser API password (or set BRIGHTDATA_BROWSERAPI_PASSWORD env var)
            browser_host: Browser API host (default: "brd.superproxy.io")
            browser_port: Browser API port (default: 9222)
            auto_create_zones: Automatically create zones if they don't exist (default: True)
            validate_token: Validate token by testing connection on init (default: False)
            rate_limit: Maximum requests per rate_period (default: 10). Set to None to disable.
            rate_period: Time period in seconds for rate limit (default: 1.0)
            ssl_verify: Whether to verify SSL certificates (default: True).
                       Set to False for sandbox/proxy environments.
            ssl_ca_cert: Path to a custom CA certificate bundle file.
                        Use when behind a corporate proxy with its own CA.

        Raises:
            ValidationError: If token is not provided and not found in environment
            AuthenticationError: If validate_token=True and token is invalid

        Example:
            >>> # Auto-load from environment
            >>> client = BrightDataClient()
            >>>
            >>> # Explicit configuration
            >>> client = BrightDataClient(
            ...     token="your_token",
            ...     timeout=60,
            ...     validate_token=True
            ... )
        """
        self.token, self.auth_source, token_origin = self._load_token(token)
        self.timeout = timeout
        self.web_unlocker_zone = web_unlocker_zone or self.DEFAULT_WEB_UNLOCKER_ZONE
        self.serp_zone = serp_zone or self.DEFAULT_SERP_ZONE
        self._browser_username = browser_username
        self._browser_password = browser_password
        self._browser_host = browser_host
        self._browser_port = browser_port
        self.auto_create_zones = auto_create_zones

        self.engine = AsyncEngine(
            self.token,
            timeout=timeout,
            rate_limit=rate_limit,
            rate_period=rate_period,
            ssl_verify=ssl_verify,
            ssl_ca_cert=ssl_ca_cert,
            auth_source=self.auth_source,
            token_origin=token_origin,
        )

        self._scrape_service: Optional[ScrapeService] = None
        self._search_service: Optional[SearchService] = None
        self._crawler_service: Optional[CrawlerService] = None
        self._web_unlocker_service: Optional[WebUnlockerService] = None
        self._datasets_client: Optional[DatasetsClient] = None
        self._scraper_studio_service: Optional[ScraperStudioService] = None
        self._browser_service: Optional[BrowserService] = None
        self._discover_service: Optional[DiscoverService] = None
        self._zone_manager: Optional[ZoneManager] = None
        self._is_connected = False
        self._account_info: Optional[Dict[str, Any]] = None
        self._zones_ensured = False

        # Store for validation during __aenter__
        self._validate_token_on_enter = validate_token

    def _ensure_initialized(self) -> None:
        """
        Ensure client is properly initialized (used as context manager).

        Raises:
            RuntimeError: If client not initialized via context manager
        """
        if self.engine._session is None:
            raise RuntimeError(
                "BrightDataClient not initialized. "
                "Use: async with BrightDataClient() as client: ..."
            )

    def _load_token(self, token: Optional[str]) -> tuple:
        """
        Resolve the API token and record where it came from.

        Resolution order: explicit parameter → environment variables
        (BRIGHTDATA_API_TOKEN, then BRIGHTDATA_API_KEY) → the credentials
        stored by the Bright Data CLI (`brightdata login`).

        Fails fast with clear error message if no token found.

        Args:
            token: Explicit token (takes precedence)

        Returns:
            Tuple of (token, auth_source, origin). auth_source is "param",
            "env", or "cli_credentials" — reported in the User-Agent so
            SDK onboarding is measurable. origin names the source in words,
            for error messages. The token itself is never logged.

        Raises:
            ValidationError: If no token found, or the token found contains
                a character that cannot be sent
        """
        if token:
            if not isinstance(token, str) or len(token.strip()) < 10:
                raise ValidationError(
                    f"Invalid token format. Token must be a string with at least 10 characters. "
                    f"Got: {type(token).__name__} with length {len(str(token))}"
                )
            origin = "the `token` argument"
            return clean_token(token, origin), "param", origin

        # Try each environment variable in turn; a blank value counts as absent
        for name in (self.TOKEN_ENV_VAR, self.TOKEN_ENV_VAR_ALT):
            origin = f"the {name} environment variable"
            env_token = clean_token(os.getenv(name), origin)
            if env_token:
                return env_token, "env", origin

        # Fall back to the CLI's stored credentials (read-only)
        origin = "the Bright Data CLI login"
        cli_token = clean_token(read_cli_credentials(), origin)
        if cli_token:
            return cli_token, "cli_credentials", origin

        # No token found - fail fast with helpful message
        raise ValidationError(
            f"API token required but not found.\n\n"
            f"Provide token in one of these ways:\n"
            f"  1. Pass as parameter: BrightDataClient(token='your_token')\n"
            f"  2. Set environment variable: {self.TOKEN_ENV_VAR}\n"
            f"  3. Log in with the Bright Data CLI: brightdata login\n\n"
            f"Get your API token from: https://brightdata.com/cp/setting/users"
        )

    async def _ensure_zones(self) -> None:
        """
        Ensure required zones exist if auto_create_zones is enabled.

        This is called automatically before the first API request.
        Only runs once per client instance.

        Raises:
            ZoneError: If zone creation fails
            AuthenticationError: If API token lacks permissions
        """
        if self._zones_ensured or not self.auto_create_zones:
            return

        if self._zone_manager is None:
            self._zone_manager = ZoneManager(self.engine)

        await self._zone_manager.ensure_required_zones(
            web_unlocker_zone=self.web_unlocker_zone,
            serp_zone=self.serp_zone,
        )
        self._zones_ensured = True

    @property
    def scrape(self) -> ScrapeService:
        """
        Access scraping services.

        Provides hierarchical access to specialized scrapers:
        - client.scrape.amazon.products(...)
        - client.scrape.linkedin.profiles(...)
        - client.scrape_url(...)

        Returns:
            ScrapeService instance for accessing scrapers

        Example:
            >>> result = client.scrape.amazon.products(
            ...     url="https://amazon.com/dp/B0123456"
            ... )
        """
        if self._scrape_service is None:
            self._scrape_service = ScrapeService(self)
        return self._scrape_service

    @property
    def search(self) -> SearchService:
        """
        Access indexed search, search engines, and platform discovery.

        Search through the appropriate category or provider:
        - client.search.business.companies(query="...", mode="instant")
        - client.search.business.people(query="...", mode="instant")
        - client.search.ecommerce.products(query={...}, mode="ludicrous")
        - client.search.google(query="...")
        - client.search.bing(query="...")
        - client.search.linkedin.jobs(...)

        Returns:
            SearchService instance for search operations

        Example:
            >>> results = client.search.google(
            ...     query="python scraping",
            ...     num_results=10
            ... )
        """
        if self._search_service is None:
            self._search_service = SearchService(self)
        return self._search_service

    @property
    def crawler(self) -> CrawlerService:
        """
        Access Crawl API services.

        Sync path (`crawl()`) returns inline results; async path
        (`trigger()` + `status()` + `download()`) returns a snapshot_id to
        poll. Each returned record carries every output format the API
        computed (markdown, html2text, page_html, ...).

        Returns:
            CrawlerService instance.

        Example:
            >>> result = await client.crawler.crawl(urls="https://example.com")
            >>> print(result.data[0]["markdown"])
        """
        if self._crawler_service is None:
            self._crawler_service = CrawlerService(self)
        return self._crawler_service

    @property
    def datasets(self) -> DatasetsClient:
        """
        Access pre-collected datasets.

        Provides access to Bright Data's datasets with filtering capabilities:
        - client.datasets.list()
        - client.datasets.linkedin_profiles.get_metadata()
        - client.datasets.linkedin_profiles.filter(...)
        - client.datasets.linkedin_profiles.download(snapshot_id)

        Returns:
            DatasetsClient instance for dataset operations

        Example:
            >>> # List available datasets
            >>> datasets = await client.datasets.list()
            >>>
            >>> # Filter LinkedIn profiles
            >>> snapshot_id = await client.datasets.linkedin_profiles.filter(
            ...     filter={"name": "industry", "operator": "=", "value": "Technology"},
            ...     records_limit=100
            ... )
            >>> data = await client.datasets.linkedin_profiles.download(snapshot_id)
        """
        if self._datasets_client is None:
            self._datasets_client = DatasetsClient(self.engine)
        return self._datasets_client

    @property
    def scraper_studio(self) -> ScraperStudioService:
        """
        Access Scraper Studio services.

        Trigger and fetch results from user-created custom scrapers
        (built via Bright Data's AI Agent, IDE, or templates).

        Returns:
            ScraperStudioService instance

        Example:
            >>> data = await client.scraper_studio.run(
            ...     collector="c_abc123",
            ...     input={"url": "https://example.com/page"},
            ... )
        """
        if self._scraper_studio_service is None:
            self._scraper_studio_service = ScraperStudioService(self)
        return self._scraper_studio_service

    @property
    def browser(self) -> BrowserService:
        """
        Access Browser API service.

        Builds CDP WebSocket URLs for connecting to Bright Data's cloud browsers
        with Playwright, Puppeteer, or Selenium.

        Credentials are resolved in order:
        1. ``browser_username`` / ``browser_password`` passed to the client
        2. ``BRIGHTDATA_BROWSERAPI_USERNAME`` / ``BRIGHTDATA_BROWSERAPI_PASSWORD`` env vars

        Returns:
            BrowserService instance

        Raises:
            ValidationError: If no browser credentials are available

        Example:
            >>> client = BrightDataClient(
            ...     browser_username="brd-customer-hl_1cdf8003-zone-scraping_browser1",
            ...     browser_password="f05i50grymt3",
            ... )
            >>> url = client.browser.get_connect_url()
            >>> # Connect with Playwright:
            >>> browser = await pw.chromium.connect_over_cdp(url)
        """
        if self._browser_service is None:
            username = self._browser_username or os.getenv("BRIGHTDATA_BROWSERAPI_USERNAME")
            password = self._browser_password or os.getenv("BRIGHTDATA_BROWSERAPI_PASSWORD")
            if not username or not password:
                raise ValidationError(
                    "Browser API credentials not provided. "
                    "Pass browser_username and browser_password to the client, or set "
                    "BRIGHTDATA_BROWSERAPI_USERNAME and BRIGHTDATA_BROWSERAPI_PASSWORD "
                    "environment variables. "
                    "Find credentials at: https://brightdata.com/cp/zones"
                )
            self._browser_service = BrowserService(
                username=username,
                password=password,
                host=self._browser_host or BrowserService.DEFAULT_HOST,
                port=self._browser_port or BrowserService.DEFAULT_PORT,
            )
        return self._browser_service

    async def test_connection(self) -> bool:
        """
        Test API connection and token validity.

        Makes a lightweight API call to verify:
        - Token is valid
        - API is reachable
        - Account is active

        Returns:
            True if connection successful, False otherwise (never raises exceptions)

        Note:
            This method never raises exceptions - it returns False for any errors
            (invalid token, network issues, etc.). This makes it safe for testing
            connectivity without exception handling.

            Client must be used as context manager before calling this method.

        Example:
            >>> async with BrightDataClient() as client:
            ...     is_valid = await client.test_connection()
            ...     if is_valid:
            ...         print("Connected successfully!")
        """
        self._ensure_initialized()
        try:
            async with self.engine.get_from_url(
                f"{self.engine.BASE_URL}/zone/get_active_zones"
            ) as response:
                if response.status == HTTPStatus.OK:
                    self._is_connected = True
                    return True
                else:
                    self._is_connected = False
                    return False

        except (asyncio.TimeoutError, OSError, Exception):
            self._is_connected = False
            return False

    async def get_account_info(self, refresh: bool = False) -> AccountInfo:
        """
        Get account information including usage, limits, and quotas.

        Note: This method caches the result by default. For fresh zone data,
        use list_zones() instead, or pass refresh=True.

        Retrieves:
        - Account status
        - Active zones
        - Usage statistics
        - Credit balance
        - Rate limits

        Args:
            refresh: If True, bypass cache and fetch fresh data (default: False)

        Returns:
            Dictionary with account information

        Raises:
            AuthenticationError: If token is invalid
            APIError: If API request fails

        Example:
            >>> # Cached version (fast)
            >>> info = await client.get_account_info()
            >>> print(f"Active zones: {len(info['zones'])}")

            >>> # Fresh data (use this after creating/deleting zones)
            >>> info = await client.get_account_info(refresh=True)
            >>> print(f"Active zones: {len(info['zones'])}")

            >>> # Or better: use list_zones() for current zone list
            >>> zones = await client.list_zones()
        """
        if self._account_info is not None and not refresh:
            return self._account_info

        self._ensure_initialized()
        try:
            async with self.engine.get_from_url(
                f"{self.engine.BASE_URL}/zone/get_active_zones"
            ) as zones_response:
                if zones_response.status == HTTPStatus.OK:
                    zones = await zones_response.json()
                    zones = zones or []

                    # Warn user if no active zones found (they might be inactive)
                    if not zones:
                        warnings.warn(
                            "No active zones found. This could mean:\n"
                            "1. Your zones might be inactive - activate them in the Bright Data dashboard\n"
                            "2. You might need to create zones first\n"
                            "3. Check your dashboard at https://brightdata.com for zone status\n\n"
                            "Note: The API only returns active zones. Inactive zones won't appear here.",
                            UserWarning,
                            stacklevel=2,
                        )

                    account_info = {
                        "zones": zones,
                        "zone_count": len(zones),
                        "token_valid": True,
                        "retrieved_at": datetime.now(timezone.utc).isoformat(),
                    }

                    self._account_info = account_info
                    return account_info

                elif zones_response.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                    error_text = await zones_response.text()
                    raise AuthenticationError(
                        f"Invalid token (HTTP {zones_response.status}): {error_text}"
                    )
                else:
                    error_text = await zones_response.text()
                    raise APIError(
                        f"Failed to get account info (HTTP {zones_response.status}): {error_text}",
                        status_code=zones_response.status,
                    )

        except (AuthenticationError, APIError):
            raise
        except Exception as e:
            raise APIError(f"Unexpected error getting account info: {str(e)}")

    async def list_zones(self) -> List[Dict[str, Any]]:
        """
        List all active zones in your Bright Data account.

        Returns:
            List of zone dictionaries with their configurations

        Raises:
            ZoneError: If zone listing fails
            AuthenticationError: If authentication fails

        Example:
            >>> async with BrightDataClient() as client:
            ...     zones = await client.list_zones()
            ...     print(f"Found {len(zones)} zones")
            ...     for zone in zones:
            ...         print(f"  - {zone['name']}: {zone.get('type', 'unknown')}")
        """
        self._ensure_initialized()
        if self._zone_manager is None:
            self._zone_manager = ZoneManager(self.engine)
        return await self._zone_manager.list_zones()

    async def delete_zone(self, zone_name: str) -> None:
        """
        Delete a zone from your Bright Data account.

        Args:
            zone_name: Name of the zone to delete

        Raises:
            ZoneError: If zone deletion fails or zone doesn't exist
            AuthenticationError: If authentication fails
            APIError: If API request fails

        Example:
            >>> # Delete a test zone
            >>> await client.delete_zone("test_zone_123")
            >>> print("Zone deleted successfully")

            >>> # With error handling
            >>> try:
            ...     await client.delete_zone("my_zone")
            ... except ZoneError as e:
            ...     print(f"Failed to delete zone: {e}")
        """
        self._ensure_initialized()
        if self._zone_manager is None:
            self._zone_manager = ZoneManager(self.engine)
        await self._zone_manager.delete_zone(zone_name)

    async def scrape_url(
        self,
        url: Union[str, List[str]],
        zone: Optional[str] = None,
        country: str = "",
        response_format: str = "raw",
        method: str = "GET",
        timeout: Optional[int] = None,
        mode: str = "sync",
        poll_interval: int = 2,
        poll_timeout: int = 30,
    ) -> Union[ScrapeResult, List[ScrapeResult]]:
        """
        Direct scraping method (flat API).

        For backward compatibility. Prefer using hierarchical API:
        client.scrape_url(...) for new code.

        Args:
            url: Single URL or list of URLs to scrape
            zone: Zone name (uses web_unlocker_zone if not provided)
            country: Country code for proxy location
            response_format: "raw" for HTML or "json" for structured data
            method: HTTP method (default: GET)
            timeout: Request timeout in seconds
            mode: "sync" (default, blocking) or "async" (non-blocking with polling)
            poll_interval: Seconds between polls (async mode only, default: 2)
            poll_timeout: Max wait time in seconds (async mode only, default: 30)
        """
        self._ensure_initialized()
        if self._web_unlocker_service is None:
            self._web_unlocker_service = WebUnlockerService(self.engine)

        zone = zone or self.web_unlocker_zone
        return await self._web_unlocker_service.scrape_async(
            url=url,
            zone=zone,
            country=country,
            response_format=response_format,
            method=method,
            timeout=timeout,
            mode=mode,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
        )

    async def discover(
        self,
        query: str,
        intent: Optional[str] = None,
        include_content: bool = False,
        country: Optional[str] = None,
        city: Optional[str] = None,
        language: Optional[str] = None,
        filter_keywords: Optional[List[str]] = None,
        num_results: Optional[int] = None,
        format: str = "json",
        timeout: int = 60,
        poll_interval: int = 2,
    ) -> DiscoverResult:
        """
        Search the web with AI-powered relevance ranking.

        Triggers a search, polls until complete, and returns ranked results.
        Uses the Discover API which adds AI relevance ranking via `intent`
        and optional full-page content extraction.

        Args:
            query: Search query string.
            intent: Why you're searching — guides AI relevance ranking.
            include_content: If True, returns page content as markdown.
            country: Country code for localized results (e.g., "us").
            city: City for localized results (e.g., "new york").
            language: Language code for localized results.
            filter_keywords: Filter results by keywords (e.g., ["sustainability"]).
            num_results: Number of results to return.
            format: Response format (default: "json").
            timeout: Max seconds to wait for results (default: 60).
            poll_interval: Seconds between status checks (default: 2).

        Returns:
            DiscoverResult with AI-ranked search results.

        Example:
            >>> async with BrightDataClient() as client:
            ...     result = await client.discover(
            ...         query="artificial intelligence trends 2026",
            ...         intent="latest AI technology developments",
            ...     )
            ...     for item in result.data:
            ...         print(f"[{item['relevance_score']:.2f}] {item['title']}")
        """
        self._ensure_initialized()
        if self._discover_service is None:
            self._discover_service = DiscoverService(self.engine)

        return await self._discover_service.search(
            query=query,
            intent=intent,
            include_content=include_content,
            country=country,
            city=city,
            language=language,
            filter_keywords=filter_keywords,
            num_results=num_results,
            format=format,
            timeout=timeout,
            poll_interval=poll_interval,
        )

    async def discover_trigger(
        self,
        query: str,
        intent: Optional[str] = None,
        include_content: bool = False,
        country: Optional[str] = None,
        city: Optional[str] = None,
        language: Optional[str] = None,
        filter_keywords: Optional[List[str]] = None,
        num_results: Optional[int] = None,
        format: str = "json",
    ) -> DiscoverJob:
        """
        Trigger a discover search and return a job for manual polling.

        Use this when you want to do other work while waiting for results.

        Args:
            query: Search query string.
            intent: Why you're searching — guides AI relevance ranking.
            include_content: If True, returns page content as markdown.
            country: Country code for localized results.
            city: City for localized results.
            language: Language code for localized results.
            filter_keywords: Filter results by keywords.
            num_results: Number of results to return.
            format: Response format (default: "json").

        Returns:
            DiscoverJob for manual polling and fetching.

        Example:
            >>> async with BrightDataClient() as client:
            ...     job = await client.discover_trigger(
            ...         query="market research SaaS pricing",
            ...         intent="competitor pricing strategies",
            ...     )
            ...     # Do other work...
            ...     await job.wait(timeout=60)
            ...     data = await job.fetch()
        """
        self._ensure_initialized()
        if self._discover_service is None:
            self._discover_service = DiscoverService(self.engine)

        return await self._discover_service.trigger(
            query=query,
            intent=intent,
            include_content=include_content,
            country=country,
            city=city,
            language=language,
            filter_keywords=filter_keywords,
            num_results=num_results,
            format=format,
        )

    async def __aenter__(self):
        """Async context manager entry."""
        await self.engine.__aenter__()

        # Validate token if requested
        if self._validate_token_on_enter:
            is_valid = await self.test_connection()
            if not is_valid:
                await self.engine.__aexit__(None, None, None)
                raise AuthenticationError("Token validation failed. Please check your API token.")

        try:
            await self._ensure_zones()
        except BaseException:
            # __aexit__ is not called when entry raises: close what entry opened.
            await self.engine.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.engine.__aexit__(exc_type, exc_val, exc_tb)

    def __repr__(self) -> str:
        """String representation for debugging."""
        token_preview = mask_token(self.token) if self.token else "None"
        status = "Connected" if self._is_connected else "Not tested"
        return f"<BrightDataClient token={token_preview} status='{status}'>"
