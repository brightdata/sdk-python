"""Amazon reviews() / reviews_trigger() must send numOfReviews as max_reviews.

The collect_by_url API bills one credit per review. Dropping the cap silently
collects every review on the product.
"""

from unittest.mock import AsyncMock, MagicMock

from brightdata.models import ScrapeResult
from brightdata.scrapers.amazon.scraper import AmazonScraper

URL = "https://www.amazon.com/dp/B094NC89P9"
REVIEWS_DATASET = "gd_le8e811kzy4ggddlq"


def _scraper() -> AmazonScraper:
    scraper = AmazonScraper(bearer_token="x" * 12, engine=MagicMock())
    scraper.workflow_executor.execute = AsyncMock(
        return_value=ScrapeResult(success=True, data=[{"review_text": "ok"}])
    )
    scraper.api_client.trigger = AsyncMock(return_value="snap_reviews")
    return scraper


class TestAmazonReviewsPayload:
    async def test_reviews_sends_max_reviews_when_num_of_reviews_set(self):
        scraper = _scraper()
        await scraper.reviews(URL, numOfReviews=20)
        payload = scraper.workflow_executor.execute.await_args.kwargs["payload"]
        assert payload == [{"url": URL, "max_reviews": 20}]
        assert scraper.workflow_executor.execute.await_args.kwargs["dataset_id"] == REVIEWS_DATASET

    async def test_reviews_omits_max_reviews_when_unset(self):
        scraper = _scraper()
        await scraper.reviews(URL)
        payload = scraper.workflow_executor.execute.await_args.kwargs["payload"]
        assert payload == [{"url": URL}]
        assert "max_reviews" not in payload[0]

    async def test_reviews_applies_cap_to_each_url(self):
        scraper = _scraper()
        urls = [URL, "https://www.amazon.com/dp/B0CRMZHDG8"]
        scraper.workflow_executor.execute = AsyncMock(
            return_value=ScrapeResult(
                success=True,
                data=[{"review_text": "a"}, {"review_text": "b"}],
            )
        )
        await scraper.reviews(urls, numOfReviews=20)
        payload = scraper.workflow_executor.execute.await_args.kwargs["payload"]
        assert payload == [
            {"url": urls[0], "max_reviews": 20},
            {"url": urls[1], "max_reviews": 20},
        ]

    async def test_reviews_trigger_sends_max_reviews_when_num_of_reviews_set(self):
        scraper = _scraper()
        await scraper.reviews_trigger(URL, numOfReviews=20)
        kwargs = scraper.api_client.trigger.await_args.kwargs
        assert kwargs["dataset_id"] == REVIEWS_DATASET
        assert kwargs["payload"] == [{"url": URL, "max_reviews": 20}]

    async def test_reviews_trigger_omits_max_reviews_when_unset(self):
        scraper = _scraper()
        await scraper.reviews_trigger(URL)
        payload = scraper.api_client.trigger.await_args.kwargs["payload"]
        assert payload == [{"url": URL}]
        assert "max_reviews" not in payload[0]
