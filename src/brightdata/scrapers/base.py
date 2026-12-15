"""
Base scraper class for all platform-specific scrapers.

Philosophy:
- Build for future intelligent routing - architecture supports auto-detection
- Each platform should feel familiar once you know one
- Scrape vs search distinction should be clear and consistent
- Platform expertise belongs in platform classes, common patterns in base class
- Single responsibility: public interface and coordination, not implementation
"""

import asyncio
import concurrent.futures
import os
import time
from abc import ABC
from collections import Counter, defaultdict, deque
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from ..constants import (
    DEFAULT_COST_PER_RECORD,
    DEFAULT_MIN_POLL_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
)
from ..core.engine import AsyncEngine
from ..exceptions import APIError, ValidationError
from ..models import ScrapeResult
from ..utils.function_detection import get_caller_function_name
from ..utils.validation import validate_url, validate_url_list
from .api_client import DatasetAPIClient
from .job import ScrapeJob
from .workflow import WorkflowExecutor


class ScraperCore:
    """
    Shared construction core for all scraper classes (collect + search).

    Owns what every scraper needs regardless of its verbs: bearer-token
    resolution (parameter or BRIGHTDATA_API_TOKEN), engine reuse-or-create,
    DatasetAPIClient, WorkflowExecutor, and async context-manager support
    for standalone usage.

    BaseWebScraper builds the URL-scrape workflow on top of this core; the
    per-platform search classes (parameter-based discovery) inherit the core
    directly, since they have no single DATASET_ID or generic scrape method.
    """

    PLATFORM_NAME: str = ""
    MIN_POLL_TIMEOUT: int = DEFAULT_MIN_POLL_TIMEOUT
    COST_PER_RECORD: float = DEFAULT_COST_PER_RECORD

    def __init__(self, bearer_token: Optional[str] = None, engine: Optional[AsyncEngine] = None):
        """
        Initialize scraper core.

        Args:
            bearer_token: Bright Data API token. If None, loads from environment.
            engine: Optional AsyncEngine instance. If provided, reuses the existing engine
                   (recommended when using via client to share connection pool and rate limiter).
                   If None, creates a new engine (for standalone usage).

        Raises:
            ValidationError: If token not provided and not in environment
        """
        self.bearer_token = bearer_token or os.getenv("BRIGHTDATA_API_TOKEN")
        if not self.bearer_token:
            raise ValidationError(
                f"Bearer token required for {self.PLATFORM_NAME or 'scraper'}. "
                f"Provide bearer_token parameter or set BRIGHTDATA_API_TOKEN environment variable."
            )

        # Reuse engine if provided (for resource efficiency), otherwise create new one
        self.engine = engine if engine is not None else AsyncEngine(self.bearer_token)
        self.api_client = DatasetAPIClient(self.engine)
        self.workflow_executor = WorkflowExecutor(
            api_client=self.api_client,
            platform_name=self.PLATFORM_NAME or None,
            cost_per_record=self.COST_PER_RECORD,
        )

    # ============================================================================
    # CONTEXT MANAGER SUPPORT (for standalone usage)
    # ============================================================================

    async def __aenter__(self):
        """
        Async context manager entry for standalone scraper usage.

        When using a scraper directly (not through BrightDataClient),
        use the context manager to ensure proper engine lifecycle management.

        Example:
            >>> async with AmazonScraper(token="...") as scraper:
            ...     result = await scraper.products(url)
        """
        await self.engine.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - cleanup engine."""
        await self.engine.__aexit__(exc_type, exc_val, exc_tb)


class BaseWebScraper(ScraperCore, ABC):
    """
    Base class for all platform-specific scrapers.

    Provides common patterns for:
    - Trigger/poll/fetch workflow (Datasets API v3)
    - URL-based scraping (scrape method)
    - Parameter-based discovery (search methods - platform-specific)
    - Data normalization and result formatting
    - Error handling and retry logic
    - Cost tracking and timing metrics

    Platform-specific scrapers inherit from this and implement:
    - DATASET_ID: Bright Data dataset identifier
    - Platform-specific search methods
    - Custom data normalization if needed

    Example:
        >>> @register("amazon")
        >>> class AmazonScraper(BaseWebScraper):
        ...     DATASET_ID = "gd_l7q7dkf244hwxbl93"
        ...
        ...     async def products_async(self, keyword: str, **kwargs):
        ...         # Platform-specific search implementation
        ...         pass
    """

    DATASET_ID: str = ""

    def __init__(self, bearer_token: Optional[str] = None, engine: Optional[AsyncEngine] = None):
        """
        Initialize platform scraper.

        Args:
            bearer_token: Bright Data API token. If None, loads from environment.
            engine: Optional AsyncEngine instance. If provided, reuses the existing engine
                   (recommended when using via client to share connection pool and rate limiter).
                   If None, creates a new engine (for standalone usage).

        Raises:
            ValidationError: If token not provided and not in environment
        """
        super().__init__(bearer_token=bearer_token, engine=engine)

        if not self.DATASET_ID:
            raise NotImplementedError(
                f"{self.__class__.__name__} must define DATASET_ID class attribute"
            )

    async def scrape_async(
        self,
        urls: Union[str, List[str]],
        include_errors: bool = True,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        poll_timeout: Optional[int] = None,
        **kwargs,
    ) -> Union[ScrapeResult, List[ScrapeResult]]:
        """
        Scrape one or more URLs asynchronously.

        This is the URL-based extraction method - provide URLs directly.
        For keyword-based discovery, use platform-specific search methods.

        Args:
            urls: Single URL string or list of URLs to scrape
            include_errors: Include error records in results
            poll_interval: Seconds between status checks (default: 10)
            poll_timeout: Maximum seconds to wait (uses MIN_POLL_TIMEOUT if None)
            **kwargs: Additional platform-specific parameters

        Returns:
            ScrapeResult for single URL, or List[ScrapeResult] for multiple URLs

        Raises:
            ValidationError: If URLs are invalid
            APIError: If API request fails
            TimeoutError: If polling timeout exceeded

        Example:
            >>> scraper = AmazonScraper(bearer_token="token")
            >>> result = await scraper.scrape_async("https://amazon.com/dp/B123")
            >>> print(result.data)
        """
        is_single = isinstance(urls, str)
        url_list = [urls] if is_single else urls

        if is_single:
            validate_url(urls)
        else:
            validate_url_list(url_list)

        payload = self._build_scrape_payload(url_list, **kwargs)
        timeout = poll_timeout or self.MIN_POLL_TIMEOUT

        sdk_function = get_caller_function_name()

        result = await self.workflow_executor.execute(
            payload=payload,
            dataset_id=self.DATASET_ID,
            poll_interval=poll_interval,
            poll_timeout=timeout,
            include_errors=include_errors,
            normalize_func=self.normalize_result,
            sdk_function=sdk_function,
        )

        return self._results_for_urls(urls, result)

    @staticmethod
    def _results_for_urls(
        urls: Union[str, List[str]], result: ScrapeResult
    ) -> Union[ScrapeResult, List[ScrapeResult]]:
        """Correlate unordered snapshot rows without assigning data by position."""
        if isinstance(urls, str):
            if isinstance(result.data, list) and len(result.data) == 1:
                result.url = urls
                result.data = result.data[0]
            return result

        if not result.success:
            # Preserve the job status, exception and timing on every failed input.
            cost = result.cost / len(urls) if result.cost is not None and urls else None
            return [replace(result, url=url, data=None, cost=cost) for url in urls]

        rows = result.data if isinstance(result.data, list) else [result.data]
        remaining = Counter(urls)
        by_url: Dict[str, deque[dict]] = defaultdict(deque)
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = row.get("input_url")
            if not key and isinstance(row.get("input"), dict):
                key = row["input"].get("url")
            # A top-level url can identify the output (e.g. a post), not the input.
            if not key and len(remaining) == 1:
                key = urls[0]
            if isinstance(key, str) and key in remaining:
                by_url[key].append(row)

        unit_cost = result.cost / len(rows) if rows and result.cost is not None else None
        results = []
        for url in urls:
            queue = by_url[url]
            remaining[url] -= 1
            # Repeated URLs consume rows in arrival order. Keep additional rows
            # (e.g. multiple reviews) together on the last occurrence.
            if queue and remaining[url]:
                matched = [queue.popleft()]
            else:
                matched = list(queue)

            error = None
            if not matched:
                error = "No matching snapshot row for this input URL"
            for row in matched:
                if "error" in row:
                    error = str(row["error"] or row.get("error_code") or "Scrape failed")
                    break

            results.append(
                replace(
                    result,
                    url=url,
                    success=error is None,
                    status="ready" if error is None else "error",
                    error=error,
                    data=matched[0] if len(matched) == 1 else matched or None,
                    row_count=len(matched),
                    cost=unit_cost * len(matched) if unit_cost is not None else None,
                )
            )
        return results

    def scrape(
        self, urls: Union[str, List[str]], **kwargs
    ) -> Union[ScrapeResult, List[ScrapeResult]]:
        """
        Scrape URLs synchronously.

        See scrape_async() for full documentation.

        Example:
            >>> scraper = AmazonScraper(bearer_token="token")
            >>> result = scraper.scrape("https://amazon.com/dp/B123")
        """
        return asyncio.run(self.scrape_async(urls, **kwargs))

    def normalize_result(self, data: Any) -> Any:
        """
        Normalize result data to consistent format.

        Base implementation returns data as-is. Override in platform-specific
        scrapers to transform API responses into consistent format.

        Args:
            data: Raw data from Bright Data API

        Returns:
            Normalized data in platform-specific format

        Example:
            >>> class AmazonScraper(BaseWebScraper):
            ...     def normalize_result(self, data):
            ...         # Transform Amazon API response
            ...         if isinstance(data, list):
            ...             return [self._normalize_product(item) for item in data]
            ...         return data
        """
        return data

    def _build_scrape_payload(self, urls: List[str], **kwargs) -> List[Dict[str, Any]]:
        """
        Build payload for scrape operation.

        Base implementation creates simple URL payload. Override to add
        platform-specific parameters.

        Args:
            urls: List of URLs to scrape
            **kwargs: Additional platform-specific parameters

        Returns:
            Payload list for Datasets API

        Example:
            >>> [{"url": "https://example.com"}]
            >>>
            >>> [{"url": "https://amazon.com/dp/B123", "reviews_count": 100}]
        """
        return [{"url": url} for url in urls]

    # ============================================================================
    # TRIGGER/STATUS/FETCH INTERFACE (Manual Control)
    # ============================================================================

    async def _trigger_scrape_async(
        self,
        urls: Union[str, List[str]],
        dataset_id: Optional[str] = None,
        sdk_function: Optional[str] = None,
        **kwargs,
    ) -> ScrapeJob:
        """
        Trigger scrape job (internal async method).

        Starts a scrape operation and returns a Job object for status checking and result fetching.
        This is the internal implementation - platform scrapers should expose their own
        typed trigger methods (e.g., products_trigger_async, profiles_trigger_async).

        Args:
            urls: URL or list of URLs to scrape
            dataset_id: Optional dataset ID (defaults to self.DATASET_ID if not provided)
            sdk_function: SDK function name for monitoring
            **kwargs: Additional platform-specific parameters

        Returns:
            ScrapeJob object with snapshot_id

        Example:
            >>> job = await scraper._trigger_scrape_async("https://example.com")
            >>> print(f"Job ID: {job.snapshot_id}")
        """
        # Validate and normalize URLs
        if isinstance(urls, str):
            validate_url(urls)
            url_list = [urls]
        else:
            validate_url_list(urls)
            url_list = urls

        # Build payload
        payload = self._build_scrape_payload(url_list, **kwargs)

        # Trigger via API (use provided dataset_id or fall back to class default)
        snapshot_id = await self.api_client.trigger(
            payload=payload,
            dataset_id=dataset_id or self.DATASET_ID,
            include_errors=True,
            sdk_function=sdk_function,
        )

        if not snapshot_id:
            raise APIError("Failed to trigger scrape - no snapshot_id returned")

        # Return Job object
        return ScrapeJob(
            snapshot_id=snapshot_id,
            api_client=self.api_client,
            platform_name=self.PLATFORM_NAME,
            cost_per_record=self.COST_PER_RECORD,
        )

    def _trigger_scrape(
        self,
        urls: Union[str, List[str]],
        dataset_id: Optional[str] = None,
        sdk_function: Optional[str] = None,
        **kwargs,
    ) -> ScrapeJob:
        """Trigger scrape job (internal sync wrapper)."""
        return _run_blocking(
            self._trigger_scrape_async(
                urls, dataset_id=dataset_id, sdk_function=sdk_function, **kwargs
            )
        )

    async def _check_status_async(self, snapshot_id: str) -> str:
        """
        Check scrape job status (internal async method).

        Args:
            snapshot_id: Snapshot identifier from trigger operation

        Returns:
            Status string: "ready", "in_progress", "error", etc.

        Example:
            >>> status = await scraper._check_status_async(snapshot_id)
            >>> print(f"Status: {status}")
        """
        return await self.api_client.get_status(snapshot_id)

    def _check_status(self, snapshot_id: str) -> str:
        """Check scrape job status (internal sync wrapper)."""
        return _run_blocking(self._check_status_async(snapshot_id))

    async def _fetch_results_async(self, snapshot_id: str, format: str = "json") -> Any:
        """
        Fetch scrape job results (internal async method).

        Args:
            snapshot_id: Snapshot identifier from trigger operation
            format: Result format ("json" or "raw")

        Returns:
            Scraped data

        Example:
            >>> data = await scraper._fetch_results_async(snapshot_id)
        """
        return await self.api_client.fetch_result(snapshot_id, format=format)

    def _fetch_results(self, snapshot_id: str, format: str = "json") -> Any:
        """Fetch scrape job results (internal sync wrapper)."""
        return _run_blocking(self._fetch_results_async(snapshot_id, format=format))

    # ============================================================================
    # PUBLIC SERVICE VERBS (drive a triggered job by snapshot_id)
    # ============================================================================
    # These let any triggered scrape be polled/fetched from the service, given
    # only its snapshot_id — the "colorless job" pattern the crawler already uses
    # (CrawlJob is data; CrawlerService.status/download own the verbs). They are
    # purely additive: the same logic that ScrapeJob.status/wait/fetch/to_result
    # run, exposed on the service so a plain snapshot_id (or a future colorless
    # snapshot) is all a caller needs.

    async def status(self, snapshot_id: str) -> str:
        """
        Check a triggered job's status by snapshot_id.

        Returns:
            Status string: "ready", "in_progress", "error", etc.

        Example:
            >>> sid = (await scraper.products_trigger(url)).snapshot_id
            >>> s = await scraper.status(sid)
        """
        return await self._check_status_async(snapshot_id)

    async def wait(
        self,
        snapshot_id: str,
        timeout: Optional[int] = None,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        verbose: bool = False,
    ) -> str:
        """
        Poll a triggered job until it is ready (by snapshot_id).

        Args:
            snapshot_id: Snapshot identifier from a trigger operation.
            timeout: Maximum seconds to wait (uses MIN_POLL_TIMEOUT if None).
            poll_interval: Seconds between status checks.
            verbose: Print status updates.

        Returns:
            Final status ("ready").

        Raises:
            TimeoutError: If timeout is reached.
            APIError: If the job fails.
        """
        wait_timeout = timeout or self.MIN_POLL_TIMEOUT
        start_time = time.time()

        while True:
            elapsed = time.time() - start_time
            if elapsed > wait_timeout:
                raise TimeoutError(f"Job {snapshot_id} timed out after {wait_timeout}s")

            current = await self.status(snapshot_id)

            if verbose:
                print(f"   [{elapsed:.1f}s] Job status: {current}")

            if current == "ready":
                return current
            elif current == "error" or current == "failed":
                raise APIError(f"Job {snapshot_id} failed with status: {current}")

            await asyncio.sleep(poll_interval)

    async def fetch(self, snapshot_id: str, format: str = "json") -> Any:
        """
        Fetch a triggered job's results by snapshot_id.

        Note: Does not check readiness. Use wait() first or check status().

        Args:
            snapshot_id: Snapshot identifier from a trigger operation.
            format: Result format ("json" or "raw").

        Returns:
            The job results.
        """
        return await self._fetch_results_async(snapshot_id, format=format)

    async def to_result(
        self,
        snapshot_id: str,
        timeout: Optional[int] = None,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
    ) -> ScrapeResult:
        """
        Wait for a triggered job to complete, fetch it, and wrap in a ScrapeResult.

        Convenience that combines wait() + fetch() + result construction, by
        snapshot_id. Cost/timing are derived from the service's own
        PLATFORM_NAME / COST_PER_RECORD, so nothing is needed beyond the id.

        Args:
            snapshot_id: Snapshot identifier from a trigger operation.
            timeout: Maximum seconds to wait (uses MIN_POLL_TIMEOUT if None).
            poll_interval: Seconds between status checks.

        Returns:
            ScrapeResult (success or, on failure, success=False with error set).
        """
        start_time = datetime.now(timezone.utc)

        try:
            await self.wait(snapshot_id, timeout=timeout, poll_interval=poll_interval)
            data = await self.fetch(snapshot_id)
            end_time = datetime.now(timezone.utc)

            record_count = len(data) if isinstance(data, list) else 1
            estimated_cost = record_count * self.COST_PER_RECORD

            return ScrapeResult(
                success=True,
                data=data,
                platform=self.PLATFORM_NAME or None,
                cost=estimated_cost,
                snapshot_id=snapshot_id,
                trigger_sent_at=start_time,
                data_fetched_at=end_time,
            )
        except Exception as e:
            return ScrapeResult(
                success=False,
                error=str(e),
                platform=self.PLATFORM_NAME or None,
                snapshot_id=snapshot_id,
                trigger_sent_at=start_time,
                data_fetched_at=datetime.now(timezone.utc),
            )

    def __repr__(self) -> str:
        """String representation for debugging."""
        platform = self.PLATFORM_NAME or self.__class__.__name__
        dataset_id = self.DATASET_ID[:20] + "..." if len(self.DATASET_ID) > 20 else self.DATASET_ID
        return f"<{platform}Scraper dataset_id={dataset_id}>"


def _run_blocking(coro):
    """
    Run coroutine in blocking mode.

    Handles both inside and outside event loop contexts.
    """
    try:
        asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(asyncio.run, coro)
            return future.result()
    except RuntimeError:
        return asyncio.run(coro)
