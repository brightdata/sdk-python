"""Exercise URL-list result handling through public scraper methods."""

import asyncio
from itertools import permutations
from unittest.mock import AsyncMock, MagicMock

import pytest

from brightdata.exceptions import APIError
from brightdata.models import ScrapeResult
from brightdata.scrapers.amazon.scraper import AmazonScraper
from brightdata.scrapers.facebook.scraper import FacebookScraper
from brightdata.scrapers.instagram.scraper import InstagramScraper
from brightdata.scrapers.linkedin.scraper import LinkedInScraper
from brightdata.scrapers.pinterest.scraper import PinterestScraper
from brightdata.scrapers.tiktok.scraper import TikTokScraper
from brightdata.sync_client import SyncLinkedInScraper

A, B, C = ("https://example.com/" + path for path in "abc")
FIRST = {"input_url": A, "name": "first"}
ERROR = {"input": {"url": B}, "error": "Unavailable", "error_code": "not_found"}
LAST = {"input_url": C, "name": "last"}


def scraper_with_result(cls, result):
    scraper = cls(bearer_token="test", engine=MagicMock())
    scraper.workflow_executor.execute = AsyncMock(return_value=result)
    return scraper


@pytest.mark.parametrize(
    "cls,method",
    [
        (LinkedInScraper, "scrape_async"),
        (LinkedInScraper, "profiles"),
        (AmazonScraper, "products"),
        (AmazonScraper, "reviews"),
        (FacebookScraper, "posts_by_url"),
        (FacebookScraper, "posts_by_profile"),
        (InstagramScraper, "profiles"),
        (PinterestScraper, "posts"),
        (TikTokScraper, "profiles"),
    ],
)
async def test_batch_preserves_input_identity_and_errors(cls, method):
    snapshot = ScrapeResult(
        success=True, data=[ERROR, LAST, FIRST], snapshot_id="snapshot", cost=0.03
    )
    scraper = scraper_with_result(cls, snapshot)
    results = await getattr(scraper, method)([A, B, C])

    assert [r.url for r in results] == [A, B, C]
    assert [r.data for r in results] == [FIRST, ERROR, LAST]
    assert [r.success for r in results] == [True, False, True]
    assert [r.status for r in results] == ["ready", "error", "ready"]
    assert results[1].error == ERROR["error"]
    assert all(r.snapshot_id == "snapshot" for r in results)
    assert sum(r.cost for r in results) == pytest.approx(snapshot.cost)
    scraper.workflow_executor.execute.assert_awaited_once()


@pytest.mark.parametrize("rows", list(permutations([FIRST, ERROR, LAST])))
async def test_order_is_independent_of_snapshot_order(rows):
    scraper = scraper_with_result(LinkedInScraper, ScrapeResult(success=True, data=list(rows)))
    results = await scraper.profiles([C, B, A])
    assert [r.data for r in results] == [LAST, ERROR, FIRST]


@pytest.mark.parametrize("rows", [[], [LAST], [LAST, {"input_url": B}, {"url": A}], None])
async def test_missing_rows_never_borrow_data_from_another_input(rows):
    scraper = scraper_with_result(LinkedInScraper, ScrapeResult(success=True, data=rows))
    missing, other = await scraper.profiles([A, C])
    assert missing.url == A and missing.data is None
    assert not missing.success and missing.status == "error" and missing.error
    assert other.url == C
    assert other.data == (LAST if rows else None)


@pytest.mark.parametrize("status", ["error", "timeout"])
async def test_failed_batch_keeps_cause_and_cardinality(status):
    cause = APIError("failed")
    snapshot = ScrapeResult(
        success=False, status=status, cause=cause, error="failed", snapshot_id="id"
    )
    scraper = scraper_with_result(LinkedInScraper, snapshot)
    results = await scraper.profiles([A, B])
    assert [r.url for r in results] == [A, B]
    for r in results:
        assert not r.success and r.status == status and r.error == "failed"
        assert r.cause is cause and r.snapshot_id == "id"
    assert results[0] is not results[1] and snapshot.url == ""


async def test_duplicate_inputs_consume_distinct_rows_once():
    second = {"input_url": A, "name": "second"}
    snapshot = ScrapeResult(success=True, data=[FIRST, LAST, second])
    results = await scraper_with_result(LinkedInScraper, snapshot).profiles([A, C, A, A])
    assert [r.data for r in results] == [FIRST, LAST, second, None]
    assert not results[-1].success


async def test_multiple_rows_for_one_input_are_not_truncated():
    second = {"input": {"url": A}, "review": "second"}
    snapshot = ScrapeResult(success=True, data=[FIRST, LAST, second], cost=0.03)
    results = await scraper_with_result(AmazonScraper, snapshot).reviews([A, C])
    assert [r.data for r in results] == [[FIRST, second], LAST]
    assert [r.row_count for r in results] == [2, 1]
    assert [r.cost for r in results] == pytest.approx([0.02, 0.01])


async def test_single_url_unwraps_as_before():
    snapshot = ScrapeResult(success=True, data=[{"name": "first"}])
    result = await scraper_with_result(LinkedInScraper, snapshot).profiles(A)
    assert result.url == A and result.data == {"name": "first"}


def test_sync_client_through_trigger_poll_and_fetch():
    scraper = LinkedInScraper(bearer_token="test", engine=MagicMock())
    scraper.api_client.trigger = AsyncMock(return_value="snapshot")
    scraper.api_client.get_status = AsyncMock(return_value="ready")
    scraper.api_client.fetch_result = AsyncMock(return_value=[ERROR, FIRST])
    loop = asyncio.new_event_loop()
    try:
        results = SyncLinkedInScraper(scraper, loop).profiles([A, B])
    finally:
        loop.close()

    assert [r.data for r in results] == [FIRST, ERROR]
    assert [r.success for r in results] == [True, False]
    assert all(r.snapshot_id == "snapshot" and r.snapshot_polled_at for r in results)
    scraper.api_client.fetch_result.assert_awaited_once_with("snapshot")


async def test_single_input_list_can_use_unkeyed_rows_but_not_foreign_rows():
    snapshot = ScrapeResult(success=True, data=[{"name": "first"}, LAST])
    results = await scraper_with_result(LinkedInScraper, snapshot).profiles([A])
    assert len(results) == 1
    assert results[0].data == {"name": "first"}


async def test_partial_failure_retains_all_matched_rows():
    rows = [FIRST, {"input": {"url": A}, "error": "Incomplete"}]
    snapshot = ScrapeResult(success=True, data=rows, cost=0)
    result, missing = await scraper_with_result(AmazonScraper, snapshot).reviews([A, B])
    assert not result.success and result.error == "Incomplete"
    assert result.data == rows and result.cost == 0
    assert missing.data is None and not missing.success
