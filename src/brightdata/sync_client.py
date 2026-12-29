"""
Synchronous client adapter for Bright Data SDK.

Provides sync interface using persistent event loop for optimal performance.
"""

import asyncio
import logging
from typing import Any, Dict, List, Literal, Optional

logger = logging.getLogger(__name__)

from .bright_search.models import BrightSearchMode, BrightSearchPage, BrightSearchQuery
from .client import BrightDataClient
from .discover.models import DiscoverResult, DiscoverSnapshot
from .models import ScrapeResult, SearchResult
from .types import AccountInfo


class SyncBrightDataClient:
    """
    Synchronous adapter for BrightDataClient.

    Uses a persistent event loop for all operations, providing better
    performance than repeated asyncio.run() calls.

    WARNING: This client is NOT thread-safe. For multi-threaded usage,
    create a separate SyncBrightDataClient per thread.

    Example:
        >>> with SyncBrightDataClient(token="...") as client:
        ...     zones = client.list_zones()
        ...     result = client.scrape.amazon.products(url)
    """

    def __init__(
        self,
        token: Optional[str] = None,
        timeout: int = 30,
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
        Initialize sync client.

        Args:
            token: Bright Data API token (or set BRIGHTDATA_API_TOKEN env var, or
                   log in once with the Bright Data CLI: `brightdata login`)
            timeout: Default request timeout in seconds
            web_unlocker_zone: Zone name for Web Unlocker API
            serp_zone: Zone name for SERP API
            browser_username: Browser API username (or set BRIGHTDATA_BROWSERAPI_USERNAME env var).
                              Optional: not needed when using
                              client.browser.resolve_connect_url(zone=...)
            browser_password: Browser API password (or set BRIGHTDATA_BROWSERAPI_PASSWORD env var)
            browser_host: Browser API host (default: "brd.superproxy.io")
            browser_port: Browser API port (default: 9222)
            auto_create_zones: Automatically create required zones if missing
            validate_token: Validate token on initialization
            rate_limit: Rate limit (requests per period)
            rate_period: Rate limit period in seconds
            ssl_verify: Whether to verify SSL certificates (default: True).
                       Set to False for sandbox/proxy environments.
            ssl_ca_cert: Path to a custom CA certificate bundle file.
                        Use when behind a corporate proxy with its own CA.
        """
        # Check if we're inside an async context
        loop_running = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop_running = False

        if loop_running:
            raise RuntimeError(
                "SyncBrightDataClient cannot be used inside an async context. "
                "Use BrightDataClient with async/await instead."
            )

        self._async_client = BrightDataClient(
            token=token,
            timeout=timeout,
            web_unlocker_zone=web_unlocker_zone,
            serp_zone=serp_zone,
            browser_username=browser_username,
            browser_password=browser_password,
            browser_host=browser_host,
            browser_port=browser_port,
            auto_create_zones=auto_create_zones,
            validate_token=False,  # Will validate during __enter__
            rate_limit=rate_limit,
            rate_period=rate_period,
            ssl_verify=ssl_verify,
            ssl_ca_cert=ssl_ca_cert,
        )
        self._validate_token = validate_token
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._scrape: Optional["SyncScrapeService"] = None
        self._search: Optional["SyncSearchService"] = None
        self._crawler: Optional["SyncCrawlerService"] = None
        self._scraper_studio: Optional["SyncScraperStudioService"] = None
        self._datasets: Optional["SyncDatasetsClient"] = None
        self._browser: Optional["SyncBrowserService"] = None

    def __enter__(self):
        """Initialize persistent event loop and async client."""
        # Create persistent loop
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        # Initialize async client
        self._loop.run_until_complete(self._async_client.__aenter__())

        # Validate token if requested
        if self._validate_token:
            is_valid = self._loop.run_until_complete(self._async_client.test_connection())
            if not is_valid:
                self.__exit__(None, None, None)
                from .exceptions import AuthenticationError

                raise AuthenticationError("Token validation failed. Token appears to be invalid.")

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Cleanup async client and event loop."""
        if self._loop is None:
            return

        try:
            # Cleanup async client
            self._loop.run_until_complete(self._async_client.__aexit__(exc_type, exc_val, exc_tb))

            # Give the event loop a moment to process any remaining callbacks
            # This helps prevent "Unclosed client session" warnings
            self._loop.run_until_complete(asyncio.sleep(0.05))

            # Cancel any remaining tasks
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()

            # Let cancellations propagate
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            logger.debug("Error during SyncBrightDataClient cleanup", exc_info=True)
        finally:
            # Close the loop
            try:
                self._loop.close()
            except Exception:
                logger.debug("Error closing event loop", exc_info=True)
            self._loop = None

    def _run(self, coro):
        """Run coroutine in persistent loop."""
        if self._loop is None:
            raise RuntimeError(
                "SyncBrightDataClient not initialized. "
                "Use: with SyncBrightDataClient() as client: ..."
            )
        return self._loop.run_until_complete(coro)

    # ========================================
    # Utility Methods
    # ========================================

    def list_zones(self) -> List[Dict[str, Any]]:
        """List all active zones."""
        return self._run(self._async_client.list_zones())

    def delete_zone(self, zone_name: str) -> None:
        """Delete a zone."""
        return self._run(self._async_client.delete_zone(zone_name))

    def get_account_info(self, refresh: bool = False) -> AccountInfo:
        """Get account information."""
        return self._run(self._async_client.get_account_info(refresh=refresh))

    def test_connection(self) -> bool:
        """Test API connection."""
        return self._run(self._async_client.test_connection())

    def scrape_url(self, url, **kwargs):
        """Scrape URL using Web Unlocker."""
        return self._run(self._async_client.scrape_url(url, **kwargs))

    def discover(self, query: str, **kwargs) -> DiscoverResult:
        """Search the web with AI-powered relevance ranking."""
        return self._run(self._async_client.discover(query, **kwargs))

    def discover_trigger(self, query: str, **kwargs) -> DiscoverSnapshot:
        """Trigger a discover search; returns a colorless DiscoverSnapshot.

        Poll/fetch with discover_status / discover_wait / discover_fetch /
        discover_to_result (by task_id). (Previously returned the async-only
        DiscoverJob, which could not be driven from sync.)
        """
        job = self._run(self._async_client.discover_trigger(query, **kwargs))
        return DiscoverSnapshot(
            task_id=job.task_id,
            query=getattr(job, "query", "") or "",
            intent=getattr(job, "intent", None),
        )

    def _discover_service(self):
        """The async DiscoverService, ensured to exist (lazy, same as the async client)."""
        svc = self._async_client._discover_service
        if svc is None:
            from .discover.service import DiscoverService

            svc = DiscoverService(self._async_client.engine)
            self._async_client._discover_service = svc
        return svc

    def discover_status(self, task_id: str) -> str:
        """Check a triggered discover search's status by task_id ('processing'/'done')."""
        return self._run(self._discover_service().status(task_id))

    def discover_wait(self, task_id: str, **kwargs) -> str:
        """Poll a triggered discover search until done, by task_id."""
        return self._run(self._discover_service().wait(task_id, **kwargs))

    def discover_fetch(self, task_id: str):
        """Fetch a triggered discover search's results by task_id."""
        return self._run(self._discover_service().fetch(task_id))

    def discover_to_result(self, task_id: str, **kwargs) -> DiscoverResult:
        """Wait + fetch + wrap a triggered discover search as DiscoverResult, by task_id."""
        return self._run(self._discover_service().to_result(task_id, **kwargs))

    # ========================================
    # Service Properties
    # ========================================

    @property
    def browser(self) -> "SyncBrowserService":
        """Access Browser API service (builds CDP WebSocket URLs)."""
        if self._browser is None:
            self._browser = SyncBrowserService(self._async_client.browser, self._run)
        return self._browser

    @property
    def scrape(self) -> "SyncScrapeService":
        """Access scraping services (sync)."""
        if self._scrape is None:
            self._scrape = SyncScrapeService(self._async_client.scrape, self._loop)
        return self._scrape

    @property
    def datasets(self) -> "SyncDatasetsClient":
        """Access pre-collected datasets (sync)."""
        if self._datasets is None:
            self._datasets = SyncDatasetsClient(self._async_client.datasets, self._loop)
        return self._datasets

    @property
    def search(self) -> "SyncSearchService":
        """Access search services (sync)."""
        if self._search is None or self._search._loop is not self._loop:
            self._search = SyncSearchService(self._async_client.search, self._loop)
        return self._search

    @property
    def crawler(self) -> "SyncCrawlerService":
        """Access crawler services (sync)."""
        if self._crawler is None:
            self._crawler = SyncCrawlerService(self._async_client.crawler, self._loop)
        return self._crawler

    @property
    def scraper_studio(self) -> "SyncScraperStudioService":
        """Access Scraper Studio services (sync)."""
        if self._scraper_studio is None:
            self._scraper_studio = SyncScraperStudioService(
                self._async_client.scraper_studio, self._loop
            )
        return self._scraper_studio

    @property
    def token(self) -> str:
        """Get API token."""
        return self._async_client.token

    def __repr__(self) -> str:
        """String representation."""
        token_preview = f"{self.token[:10]}...{self.token[-5:]}" if self.token else "None"
        status = "Initialized" if self._loop else "Not initialized"
        return f"<SyncBrightDataClient token={token_preview} status='{status}'>"


# ============================================================================
# SYNC BROWSER SERVICE
# ============================================================================


class SyncBrowserService:
    """Sync wrapper for BrowserService."""

    def __init__(self, async_service, run):
        # `run` is the client's _run, not its loop: get_connect_url() needs no
        # loop and must keep working on a client that was never entered.
        self._async = async_service
        self._run = run

    def get_connect_url(self, country: Optional[str] = None) -> str:
        """Return the CDP URL built from the credentials given to the client."""
        return self._async.get_connect_url(country)

    def resolve_connect_url(self, zone: str, country: Optional[str] = None) -> str:
        """Look up a zone's credentials with the API token and return the CDP URL."""
        return self._run(self._async.resolve_connect_url(zone, country))


# ============================================================================
# SYNC SCRAPE SERVICE
# ============================================================================


class SyncScrapeService:
    """Sync wrapper for ScrapeService."""

    def __init__(self, async_service, loop):
        self._async = async_service
        self._loop = loop
        self._amazon = None
        self._linkedin = None
        self._instagram = None
        self._facebook = None
        self._chatgpt = None
        self._pinterest = None
        self._tiktok = None
        self._youtube = None
        self._reddit = None
        self._perplexity = None
        self._digikey = None
        self._x = None

    @property
    def amazon(self) -> "SyncAmazonScraper":
        if self._amazon is None:
            self._amazon = SyncAmazonScraper(self._async.amazon, self._loop)
        return self._amazon

    @property
    def linkedin(self) -> "SyncLinkedInScraper":
        if self._linkedin is None:
            self._linkedin = SyncLinkedInScraper(self._async.linkedin, self._loop)
        return self._linkedin

    @property
    def instagram(self) -> "SyncInstagramScraper":
        if self._instagram is None:
            self._instagram = SyncInstagramScraper(self._async.instagram, self._loop)
        return self._instagram

    @property
    def facebook(self) -> "SyncFacebookScraper":
        if self._facebook is None:
            self._facebook = SyncFacebookScraper(self._async.facebook, self._loop)
        return self._facebook

    @property
    def chatgpt(self) -> "SyncChatGPTScraper":
        if self._chatgpt is None:
            self._chatgpt = SyncChatGPTScraper(self._async.chatgpt, self._loop)
        return self._chatgpt

    @property
    def pinterest(self) -> "SyncPinterestScraper":
        if self._pinterest is None:
            self._pinterest = SyncPinterestScraper(self._async.pinterest, self._loop)
        return self._pinterest

    @property
    def tiktok(self) -> "SyncTikTokScraper":
        if self._tiktok is None:
            self._tiktok = SyncTikTokScraper(self._async.tiktok, self._loop)
        return self._tiktok

    @property
    def youtube(self) -> "SyncYouTubeScraper":
        if self._youtube is None:
            self._youtube = SyncYouTubeScraper(self._async.youtube, self._loop)
        return self._youtube

    @property
    def reddit(self) -> "SyncRedditScraper":
        if self._reddit is None:
            self._reddit = SyncRedditScraper(self._async.reddit, self._loop)
        return self._reddit

    @property
    def perplexity(self) -> "SyncPerplexityScraper":
        if self._perplexity is None:
            self._perplexity = SyncPerplexityScraper(self._async.perplexity, self._loop)
        return self._perplexity

    @property
    def digikey(self) -> "SyncDigiKeyScraper":
        if self._digikey is None:
            self._digikey = SyncDigiKeyScraper(self._async.digikey, self._loop)
        return self._digikey

    @property
    def x(self) -> "SyncXScraper":
        if self._x is None:
            self._x = SyncXScraper(self._async.x, self._loop)
        return self._x


class SyncAmazonScraper:
    """Sync wrapper for AmazonScraper - COMPLETE with all methods."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Products
    def products(self, url, **kwargs) -> ScrapeResult:
        """Scrape Amazon product details."""
        return self._loop.run_until_complete(self._async.products(url, **kwargs))

    def products_trigger(self, url, **kwargs):
        """Trigger Amazon products scrape."""
        return self._loop.run_until_complete(self._async.products_trigger(url, **kwargs))

    def products_status(self, snapshot_id):
        """Check Amazon products scrape status."""
        return self._loop.run_until_complete(self._async.products_status(snapshot_id))

    def products_fetch(self, snapshot_id):
        """Fetch Amazon products scrape results."""
        return self._loop.run_until_complete(self._async.products_fetch(snapshot_id))

    # Reviews
    def reviews(self, url, **kwargs) -> ScrapeResult:
        """Scrape Amazon reviews."""
        return self._loop.run_until_complete(self._async.reviews(url, **kwargs))

    def reviews_trigger(self, url, **kwargs):
        """Trigger Amazon reviews scrape."""
        return self._loop.run_until_complete(self._async.reviews_trigger(url, **kwargs))

    def reviews_status(self, snapshot_id):
        """Check Amazon reviews scrape status."""
        return self._loop.run_until_complete(self._async.reviews_status(snapshot_id))

    def reviews_fetch(self, snapshot_id):
        """Fetch Amazon reviews scrape results."""
        return self._loop.run_until_complete(self._async.reviews_fetch(snapshot_id))

    # Sellers
    def sellers(self, url, **kwargs) -> ScrapeResult:
        """Scrape Amazon sellers."""
        return self._loop.run_until_complete(self._async.sellers(url, **kwargs))

    def sellers_trigger(self, url, **kwargs):
        """Trigger Amazon sellers scrape."""
        return self._loop.run_until_complete(self._async.sellers_trigger(url, **kwargs))

    def sellers_status(self, snapshot_id):
        """Check Amazon sellers scrape status."""
        return self._loop.run_until_complete(self._async.sellers_status(snapshot_id))

    def sellers_fetch(self, snapshot_id):
        """Fetch Amazon sellers scrape results."""
        return self._loop.run_until_complete(self._async.sellers_fetch(snapshot_id))


class SyncLinkedInScraper:
    """Sync wrapper for LinkedInScraper - COMPLETE with all methods."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Posts - Call async methods (posts) not sync wrappers (posts_sync)
    # because sync wrappers use asyncio.run() which conflicts with our persistent loop
    def posts(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts(url, **kwargs))

    def posts_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(url, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    # Jobs
    def jobs(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.jobs(url, **kwargs))

    def jobs_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.jobs_trigger(url, **kwargs))

    def jobs_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.jobs_status(snapshot_id))

    def jobs_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.jobs_fetch(snapshot_id))

    # Profiles
    def profiles(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(url, **kwargs))

    def profiles_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_trigger(url, **kwargs))

    def profiles_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_status(snapshot_id))

    def profiles_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_fetch(snapshot_id))

    # Companies
    def companies(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.companies(url, **kwargs))

    def companies_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.companies_trigger(url, **kwargs))

    def companies_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.companies_status(snapshot_id))

    def companies_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.companies_fetch(snapshot_id))


class SyncInstagramScraper:
    """Sync wrapper for InstagramScraper - COMPLETE with all methods."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Profiles - NOTE: Must call async methods (not _sync wrappers) because they use asyncio.run()
    def profiles(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(url, **kwargs))

    def profiles_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_trigger(url, **kwargs))

    def profiles_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_status(snapshot_id))

    def profiles_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_fetch(snapshot_id))

    # Posts
    def posts(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts(url, **kwargs))

    def posts_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(url, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    # Comments
    def comments(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.comments(url, **kwargs))

    def comments_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.comments_trigger(url, **kwargs))

    def comments_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_status(snapshot_id))

    def comments_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_fetch(snapshot_id))

    # Reels
    def reels(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.reels(url, **kwargs))

    def reels_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.reels_trigger(url, **kwargs))

    def reels_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.reels_status(snapshot_id))

    def reels_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.reels_fetch(snapshot_id))


class SyncFacebookScraper:
    """Sync wrapper for FacebookScraper - COMPLETE with all methods."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Posts by profile - NOTE: Must call async methods (not _sync wrappers) because they use asyncio.run()
    def posts_by_profile(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile(url, **kwargs))

    def posts_by_profile_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile_trigger(url, **kwargs))

    def posts_by_profile_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_profile_status(snapshot_id))

    def posts_by_profile_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_profile_fetch(snapshot_id))

    # Posts by group
    def posts_by_group(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_group(url, **kwargs))

    def posts_by_group_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_group_trigger(url, **kwargs))

    def posts_by_group_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_group_status(snapshot_id))

    def posts_by_group_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_group_fetch(snapshot_id))

    # Posts by URL
    def posts_by_url(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_url(url, **kwargs))

    def posts_by_url_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_url_trigger(url, **kwargs))

    def posts_by_url_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_url_status(snapshot_id))

    def posts_by_url_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_url_fetch(snapshot_id))

    # Comments
    def comments(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.comments(url, **kwargs))

    def comments_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.comments_trigger(url, **kwargs))

    def comments_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_status(snapshot_id))

    def comments_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_fetch(snapshot_id))

    # Reels
    def reels(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.reels(url, **kwargs))

    def reels_trigger(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.reels_trigger(url, **kwargs))

    def reels_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.reels_status(snapshot_id))

    def reels_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.reels_fetch(snapshot_id))


class SyncChatGPTScraper:
    """Sync wrapper for ChatGPTScraper - COMPLETE with all methods."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Prompt - Call async methods (prompt) not sync wrappers (prompt_sync)
    # because sync wrappers use asyncio.run() which conflicts with our persistent loop
    def prompt(self, prompt_text, **kwargs):
        return self._loop.run_until_complete(self._async.prompt(prompt_text, **kwargs))

    def prompt_trigger(self, prompt_text, **kwargs):
        return self._loop.run_until_complete(self._async.prompt_trigger(prompt_text, **kwargs))

    def prompt_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.prompt_status(snapshot_id))

    def prompt_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.prompt_fetch(snapshot_id))

    # Prompts (batch)
    def prompts(self, prompts, **kwargs):
        return self._loop.run_until_complete(self._async.prompts(prompts, **kwargs))

    def prompts_trigger(self, prompts, **kwargs):
        return self._loop.run_until_complete(self._async.prompts_trigger(prompts, **kwargs))

    def prompts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.prompts_status(snapshot_id))

    def prompts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.prompts_fetch(snapshot_id))


class SyncTikTokScraper:
    """Sync wrapper for TikTokScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Profiles
    def profiles(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(*args, **kwargs))

    def profiles_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_trigger(*args, **kwargs))

    def profiles_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_status(snapshot_id))

    def profiles_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_fetch(snapshot_id))

    # Posts
    def posts(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts(*args, **kwargs))

    def posts_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(*args, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    # Comments
    def comments(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments(*args, **kwargs))

    def comments_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments_trigger(*args, **kwargs))

    def comments_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_status(snapshot_id))

    def comments_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_fetch(snapshot_id))

    # Fast API variants
    def posts_by_profile_fast(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile_fast(*args, **kwargs))

    def posts_by_url_fast(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_url_fast(*args, **kwargs))

    def posts_by_search_url_fast(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_search_url_fast(*args, **kwargs))


class SyncYouTubeScraper:
    """Sync wrapper for YouTubeScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Videos
    def videos(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos(*args, **kwargs))

    def videos_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_trigger(*args, **kwargs))

    def videos_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.videos_status(snapshot_id))

    def videos_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.videos_fetch(snapshot_id))

    # Channels
    def channels(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.channels(*args, **kwargs))

    def channels_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.channels_trigger(*args, **kwargs))

    def channels_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.channels_status(snapshot_id))

    def channels_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.channels_fetch(snapshot_id))

    # Comments
    def comments(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments(*args, **kwargs))

    def comments_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments_trigger(*args, **kwargs))

    def comments_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_status(snapshot_id))

    def comments_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_fetch(snapshot_id))


class SyncRedditScraper:
    """Sync wrapper for RedditScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Posts
    def posts(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts(*args, **kwargs))

    def posts_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(*args, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    # Comments
    def comments(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments(*args, **kwargs))

    def comments_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.comments_trigger(*args, **kwargs))

    def comments_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_status(snapshot_id))

    def comments_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.comments_fetch(snapshot_id))

    # Discovery
    def posts_by_keyword(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_keyword(*args, **kwargs))

    def posts_by_subreddit(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_subreddit(*args, **kwargs))


class SyncPerplexityScraper:
    """Sync wrapper for PerplexityScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def search(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.search(*args, **kwargs))

    def search_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.search_trigger(*args, **kwargs))

    def search_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.search_status(snapshot_id))

    def search_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.search_fetch(snapshot_id))


class SyncDigiKeyScraper:
    """Sync wrapper for DigiKeyScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Products
    def products(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.products(*args, **kwargs))

    def products_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.products_trigger(*args, **kwargs))

    def products_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.products_status(snapshot_id))

    def products_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.products_fetch(snapshot_id))

    # Discover by category
    def discover_by_category(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.discover_by_category(*args, **kwargs))

    def discover_by_category_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(
            self._async.discover_by_category_trigger(*args, **kwargs)
        )

    def discover_by_category_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.discover_by_category_status(snapshot_id))

    def discover_by_category_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.discover_by_category_fetch(snapshot_id))


class SyncXScraper:
    """Sync wrapper for XScraper (X / Twitter)."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    # Posts - collect by URL
    def posts(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts(*args, **kwargs))

    def posts_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(*args, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    # Posts - discover by profile URL
    def posts_by_profile(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile(*args, **kwargs))

    def posts_by_profile_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile_trigger(*args, **kwargs))

    def posts_by_profile_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_profile_status(snapshot_id))

    def posts_by_profile_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_profile_fetch(snapshot_id))

    # Posts - discover by profiles array
    def posts_by_profiles_array(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profiles_array(*args, **kwargs))

    def posts_by_profiles_array_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(
            self._async.posts_by_profiles_array_trigger(*args, **kwargs)
        )

    def posts_by_profiles_array_status(self, snapshot_id):
        return self._loop.run_until_complete(
            self._async.posts_by_profiles_array_status(snapshot_id)
        )

    def posts_by_profiles_array_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_by_profiles_array_fetch(snapshot_id))

    # Profiles - collect by URL
    def profiles(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(*args, **kwargs))

    def profiles_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_trigger(*args, **kwargs))

    def profiles_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_status(snapshot_id))

    def profiles_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_fetch(snapshot_id))

    # Profiles - discover by user name
    def profiles_by_username(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_by_username(*args, **kwargs))

    def profiles_by_username_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(
            self._async.profiles_by_username_trigger(*args, **kwargs)
        )

    def profiles_by_username_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_by_username_status(snapshot_id))

    def profiles_by_username_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_by_username_fetch(snapshot_id))


# ============================================================================
# SYNC SEARCH SERVICE
# ============================================================================


class SyncBusinessSearchService:
    """Synchronous company and professional search through search.business."""

    def __init__(self, search_service: "SyncSearchService"):
        self._search_service = search_service

    def companies(
        self, query: BrightSearchQuery, *, mode: BrightSearchMode, **kwargs
    ) -> BrightSearchPage:
        """Return one company page; options match search.business.companies()."""
        self._search_service._ensure_initialized()
        return self._search_service._loop.run_until_complete(
            self._search_service._async.business.companies(query, mode=mode, **kwargs)
        )

    def people(
        self, query: BrightSearchQuery, *, mode: BrightSearchMode, **kwargs
    ) -> BrightSearchPage:
        """Return one professional page; options match search.business.people()."""
        self._search_service._ensure_initialized()
        return self._search_service._loop.run_until_complete(
            self._search_service._async.business.people(query, mode=mode, **kwargs)
        )


class SyncEcommerceSearchService:
    """Synchronous product search through search.ecommerce."""

    def __init__(self, search_service: "SyncSearchService"):
        self._search_service = search_service

    def products(
        self, query: Dict[str, Any], *, mode: Literal["ludicrous"], **kwargs
    ) -> BrightSearchPage:
        """Return one product page; options match search.ecommerce.products()."""
        self._search_service._ensure_initialized()
        return self._search_service._loop.run_until_complete(
            self._search_service._async.ecommerce.products(query, mode=mode, **kwargs)
        )


class SyncSearchService:
    """Sync wrapper for SearchService - COMPLETE."""

    def __init__(self, async_service, loop):
        self._async = async_service
        self._loop = loop
        self._amazon = None
        self._linkedin = None
        self._instagram = None
        self._pinterest = None
        self._tiktok = None
        self._youtube = None

        self._business: Optional["SyncBusinessSearchService"] = None
        self._ecommerce: Optional["SyncEcommerceSearchService"] = None

    def _ensure_initialized(self) -> None:
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError(
                "SyncBrightDataClient not initialized. "
                "Use: with SyncBrightDataClient() as client: ..."
            )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        raise RuntimeError(
            "SyncBrightDataClient cannot be used inside an async context. "
            "Use BrightDataClient with async/await instead."
        )

    @property
    def business(self) -> "SyncBusinessSearchService":
        """Business Search: companies() and people()."""
        if self._business is None:
            self._business = SyncBusinessSearchService(self)
        return self._business

    @property
    def ecommerce(self) -> "SyncEcommerceSearchService":
        """E-commerce search: products()."""
        if self._ecommerce is None:
            self._ecommerce = SyncEcommerceSearchService(self)
        return self._ecommerce

    def google(self, query, **kwargs) -> SearchResult:
        """Search Google."""
        return self._loop.run_until_complete(self._async.google(query, **kwargs))

    def bing(self, query, **kwargs) -> SearchResult:
        """Search Bing."""
        return self._loop.run_until_complete(self._async.bing(query, **kwargs))

    def yandex(self, query, **kwargs) -> SearchResult:
        """Search Yandex."""
        return self._loop.run_until_complete(self._async.yandex(query, **kwargs))

    @property
    def amazon(self) -> "SyncAmazonSearchScraper":
        """Amazon search service."""
        if self._amazon is None:
            self._amazon = SyncAmazonSearchScraper(self._async.amazon, self._loop)
        return self._amazon

    @property
    def linkedin(self) -> "SyncLinkedInSearchScraper":
        """LinkedIn search service."""
        if self._linkedin is None:
            self._linkedin = SyncLinkedInSearchScraper(self._async.linkedin, self._loop)
        return self._linkedin

    @property
    def instagram(self) -> "SyncInstagramSearchScraper":
        """Instagram search service."""
        if self._instagram is None:
            self._instagram = SyncInstagramSearchScraper(self._async.instagram, self._loop)
        return self._instagram

    @property
    def chatgpt(self) -> "SyncChatGPTSearchService":
        """ChatGPT search service."""
        return SyncChatGPTSearchService(self._async.chatgpt, self._loop)

    @property
    def pinterest(self) -> "SyncPinterestSearchScraper":
        """Pinterest search service."""
        if self._pinterest is None:
            self._pinterest = SyncPinterestSearchScraper(self._async.pinterest, self._loop)
        return self._pinterest

    @property
    def tiktok(self) -> "SyncTikTokSearchScraper":
        """TikTok search service."""
        if self._tiktok is None:
            self._tiktok = SyncTikTokSearchScraper(self._async.tiktok, self._loop)
        return self._tiktok

    @property
    def youtube(self) -> "SyncYouTubeSearchScraper":
        """YouTube search service."""
        if self._youtube is None:
            self._youtube = SyncYouTubeSearchScraper(self._async.youtube, self._loop)
        return self._youtube


class SyncAmazonSearchScraper:
    """Sync wrapper for AmazonSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def products(self, keyword=None, **kwargs):
        return self._loop.run_until_complete(self._async.products(keyword=keyword, **kwargs))


class SyncLinkedInSearchScraper:
    """Sync wrapper for LinkedInSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def posts(self, profile_url, **kwargs):
        return self._loop.run_until_complete(self._async.posts(profile_url, **kwargs))

    def profiles(self, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(**kwargs))

    def jobs(self, **kwargs):
        return self._loop.run_until_complete(self._async.jobs(**kwargs))


class SyncInstagramSearchScraper:
    """Sync wrapper for InstagramSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def posts(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts(url, **kwargs))

    def reels(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.reels(url, **kwargs))

    def profiles(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(*args, **kwargs))

    def reels_all(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.reels_all(*args, **kwargs))


class SyncChatGPTSearchService:
    """Sync wrapper for ChatGPTSearchService."""

    def __init__(self, async_service, loop):
        self._async = async_service
        self._loop = loop

    def prompt(self, prompt, **kwargs):
        """Send prompt(s) to ChatGPT via search service."""
        return self._loop.run_until_complete(self._async.prompt(prompt, **kwargs))


class SyncPinterestScraper:
    """Sync wrapper for PinterestScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def posts(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts(url, **kwargs))

    def posts_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_trigger(*args, **kwargs))

    def posts_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_status(snapshot_id))

    def posts_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.posts_fetch(snapshot_id))

    def profiles(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(url, **kwargs))

    def profiles_trigger(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles_trigger(*args, **kwargs))

    def profiles_status(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_status(snapshot_id))

    def profiles_fetch(self, snapshot_id):
        return self._loop.run_until_complete(self._async.profiles_fetch(snapshot_id))


class SyncPinterestSearchScraper:
    """Sync wrapper for PinterestSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def posts_by_keyword(self, keyword, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_keyword(keyword, **kwargs))

    def posts_by_profile(self, url, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile(url, **kwargs))

    def profiles(self, keyword, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(keyword, **kwargs))


class SyncTikTokSearchScraper:
    """Sync wrapper for TikTokSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def profiles(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.profiles(*args, **kwargs))

    def posts_by_keyword(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_keyword(*args, **kwargs))

    def posts_by_profile(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_profile(*args, **kwargs))

    def posts_by_url(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.posts_by_url(*args, **kwargs))


class SyncYouTubeSearchScraper:
    """Sync wrapper for YouTubeSearchScraper."""

    def __init__(self, async_scraper, loop):
        self._async = async_scraper
        self._loop = loop

    def videos_by_keyword(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_by_keyword(*args, **kwargs))

    def videos_by_hashtag(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_by_hashtag(*args, **kwargs))

    def videos_by_channel(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_by_channel(*args, **kwargs))

    def videos_by_explore(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_by_explore(*args, **kwargs))

    def videos_by_search_filters(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.videos_by_search_filters(*args, **kwargs))

    def channels_by_keyword(self, *args, **kwargs):
        return self._loop.run_until_complete(self._async.channels_by_keyword(*args, **kwargs))


# ============================================================================
# SYNC CRAWLER SERVICE
# ============================================================================


class SyncCrawlerService:
    """Sync wrapper for CrawlerService — see brightdata.crawler.CrawlerService."""

    def __init__(self, async_service, loop):
        self._async = async_service
        self._loop = loop

    def crawl(self, urls, **kwargs):
        """Sync path — POST /scrape, returns CrawlResult inline."""
        return self._loop.run_until_complete(self._async.crawl(urls, **kwargs))

    def trigger(self, urls, **kwargs):
        """Async path step 1 — POST /trigger, returns CrawlJob."""
        return self._loop.run_until_complete(self._async.trigger(urls, **kwargs))

    def status(self, snapshot_id):
        """Async path step 2 — GET /progress/<id>, returns status string."""
        return self._loop.run_until_complete(self._async.status(snapshot_id))

    def download(self, snapshot_id, **kwargs):
        """Async path step 3 — poll until ready, then GET /snapshot/<id>."""
        return self._loop.run_until_complete(self._async.download(snapshot_id, **kwargs))


# ============================================================================
# SYNC SCRAPER STUDIO SERVICE
# ============================================================================


class SyncScraperStudioService:
    """Sync wrapper for ScraperStudioService."""

    def __init__(self, async_service, loop):
        self._async = async_service
        self._loop = loop

    def run(self, collector, input, timeout=180, poll_interval=10):
        """Trigger scrape and wait for results."""
        return self._loop.run_until_complete(
            self._async.run(collector, input, timeout=timeout, poll_interval=poll_interval)
        )

    def trigger(self, collector, input):
        """Trigger scrape, return job object."""
        return self._loop.run_until_complete(self._async.trigger(collector, input))

    def status(self, job_id):
        """Check job status."""
        return self._loop.run_until_complete(self._async.status(job_id))

    def fetch(self, response_id):
        """Fetch results."""
        return self._loop.run_until_complete(self._async.fetch(response_id))


# ============================================================================
# SYNC DATASETS CLIENT
# ============================================================================


class SyncDatasetsClient:
    """Sync wrapper for DatasetsClient — access pre-collected datasets.

    Mirrors the async DatasetsClient: ``list()`` plus dynamic dataset access
    via ``__getattr__`` (e.g. ``client.datasets.imdb_movies``), each returning
    a SyncDataset.
    """

    def __init__(self, async_datasets, loop):
        self._async = async_datasets
        self._loop = loop
        self._cache: dict = {}

    def list(self):
        """List all available datasets."""
        return self._loop.run_until_complete(self._async.list())

    def __getattr__(self, name):
        # Guard: never recurse for private/dunder attrs (e.g. during init/copy).
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._cache:
            # getattr on the async client triggers its registry import + instantiation;
            # raises AttributeError with the available-datasets list for unknown names.
            self._cache[name] = SyncDataset(getattr(self._async, name), self._loop)
        return self._cache[name]


class SyncDataset:
    """Sync wrapper for a single dataset (BaseDataset)."""

    def __init__(self, async_dataset, loop):
        self._async = async_dataset
        self._loop = loop

    def __call__(self, *args, **kwargs):
        """Filter the dataset and create a snapshot — returns snapshot_id."""
        return self._loop.run_until_complete(self._async(*args, **kwargs))

    def download(self, snapshot_id, **kwargs):
        """Poll until ready, then download snapshot data."""
        return self._loop.run_until_complete(self._async.download(snapshot_id, **kwargs))

    def get_status(self, snapshot_id):
        """Check snapshot status."""
        return self._loop.run_until_complete(self._async.get_status(snapshot_id))

    def sample(self, records_limit=10):
        """Get a sample of records without specifying a filter."""
        return self._loop.run_until_complete(self._async.sample(records_limit=records_limit))

    def get_metadata(self):
        """Get the dataset's field schema."""
        return self._loop.run_until_complete(self._async.get_metadata())
