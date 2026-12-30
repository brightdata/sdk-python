"""
Tests for the Browser API service: connect URLs from explicit credentials
(`get_connect_url`) and from the API token alone (`resolve_connect_url`).

The lookup tests run through the real AsyncEngine with a fake HTTP session, so
the engine's status-to-exception translation is exercised, not imitated.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote, urlsplit

import pytest

from brightdata import BrightDataClient, SyncBrightDataClient
from brightdata.browser.service import BrowserService
from brightdata.core.engine import AsyncEngine
from brightdata.exceptions import (
    APIError,
    AuthenticationError,
    RateLimitError,
    ValidationError,
    ZoneError,
)
from brightdata.sync_client import SyncBrowserService

CUSTOMER = "hl_test123"
PASSWORD = "s3cretpw0rd42"
ZONES = [
    {"name": "my_browser", "type": "browser_api"},
    {"name": "sdk_unlocker", "type": "unblocker"},
    {"name": "other_browser", "type": "browser_api"},
]
ZONES_PAGE = "https://brightdata.com/cp/zones"


@pytest.fixture(autouse=True)
def _no_browser_env(monkeypatch):
    """client.py loads the repo .env at import; a developer's file may set these."""
    monkeypatch.delenv("BRIGHTDATA_BROWSERAPI_USERNAME", raising=False)
    monkeypatch.delenv("BRIGHTDATA_BROWSERAPI_PASSWORD", raising=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _response(status, body):
    """Everything the engine touches on a response, on both branches."""
    r = MagicMock()
    r.status = status
    r.headers = {}
    r.json = AsyncMock(return_value=body)
    r.text = AsyncMock(return_value=body if isinstance(body, str) else json.dumps(body))
    r.release = AsyncMock()
    r.close = MagicMock()  # aiohttp's close() is sync
    return r


def _engine(routes):
    """
    A real AsyncEngine whose HTTP session answers from `routes`.

    `routes` maps an endpoint to `(status, body)` or to a function of the
    request's query params returning that pair. A request to an endpoint
    with no route fails the test. Returns `(engine, calls)`, where `calls`
    lists every request as `(endpoint, params)`.
    """
    engine = AsyncEngine("t" * 12)
    calls = []

    async def handler(**kwargs):
        endpoint = kwargs["url"].removeprefix(AsyncEngine.BASE_URL)
        params = kwargs.get("params")
        calls.append((endpoint, params))
        assert endpoint in routes, f"unexpected request to {endpoint}"
        route = routes[endpoint]
        status, body = route(params) if callable(route) else route
        return _response(status, body)

    engine._session = MagicMock()
    engine._session.headers = {}
    engine._session.request = AsyncMock(side_effect=handler)
    return engine, calls


def _routes(overrides=None):
    routes = {
        "/status": (200, {"status": "active", "customer": CUSTOMER, "can_make_requests": False}),
        "/zone/passwords": (200, {"passwords": [PASSWORD]}),
        "/zone/get_active_zones": (200, ZONES),
    }
    routes.update(overrides or {})
    return routes


def _service(overrides=None, **kwargs):
    engine, calls = _engine(_routes(overrides))
    return BrowserService(engine=engine, **kwargs), calls


def _endpoints(calls):
    return [endpoint for endpoint, _ in calls]


# ---------------------------------------------------------------------------
# get_connect_url — explicit credentials, no network
# ---------------------------------------------------------------------------


class TestGetConnectUrl:
    def test_builds_url_from_explicit_credentials(self):
        service = BrowserService("brd-customer-abc-zone-mybrowser", "pass")
        assert (
            service.get_connect_url()
            == "wss://brd-customer-abc-zone-mybrowser:pass@brd.superproxy.io:9222"
        )

    def test_appends_country_to_username(self):
        service = BrowserService("brd-customer-abc-zone-mybrowser", "pass")
        assert (
            service.get_connect_url(country="us")
            == "wss://brd-customer-abc-zone-mybrowser-country-us:pass@brd.superproxy.io:9222"
        )

    def test_custom_host_and_port(self):
        service = BrowserService("user", "pass", host="browser.example.com", port=1234)
        assert service.get_connect_url() == "wss://user:pass@browser.example.com:1234"

    def test_characters_a_url_cannot_carry_are_percent_encoded(self):
        service = BrowserService("user@corp", "p@ss:w/rd#1%")
        assert service.get_connect_url() == (
            "wss://user%40corp:p%40ss%3Aw%2Frd%231%25@brd.superproxy.io:9222"
        )

    def test_characters_a_url_allows_are_left_as_they_are(self):
        service = BrowserService("brd-customer-hl_1-zone-z_1", "aZ09-._~!$&'()*+,")
        assert service.get_connect_url() == (
            "wss://brd-customer-hl_1-zone-z_1:aZ09-._~!$&'()*+,@brd.superproxy.io:9222"
        )

    @pytest.mark.parametrize(
        "password", ["p%ss", "p%41ss", "p/ss", "p#ss", "p?ss", "p ss", "p;ss=", "pässwörd"]
    )
    def test_credentials_parse_back_unchanged(self, password):
        # CDP clients decode the URL's credentials before sending them.
        parts = urlsplit(BrowserService("user@corp", password).get_connect_url())
        assert (parts.hostname, parts.port) == ("brd.superproxy.io", 9222)
        assert (unquote(parts.username), unquote(parts.password)) == ("user@corp", password)

    def test_raises_without_credentials(self):
        with pytest.raises(ValidationError, match="Browser API credentials") as exc_info:
            BrowserService().get_connect_url()
        assert "resolve_connect_url" in str(exc_info.value)

    @pytest.mark.parametrize("username, password", [("user", None), (None, "pass"), ("", "")])
    def test_raises_with_partial_credentials(self, username, password):
        with pytest.raises(ValidationError, match="Browser API credentials"):
            BrowserService(username, password).get_connect_url()


# ---------------------------------------------------------------------------
# resolve_connect_url — credentials looked up with the API token
# ---------------------------------------------------------------------------


class TestResolveConnectUrl:
    async def test_builds_url_from_the_two_lookups(self):
        service, calls = _service()

        url = await service.resolve_connect_url("my_browser")

        assert url == (
            f"wss://brd-customer-{CUSTOMER}-zone-my_browser:{PASSWORD}@brd.superproxy.io:9222"
        )
        assert calls == [("/status", None), ("/zone/passwords", {"zone": "my_browser"})]

    async def test_appends_country_to_username(self):
        service, _ = _service()

        url = await service.resolve_connect_url("my_browser", country="us")

        assert url == (
            f"wss://brd-customer-{CUSTOMER}-zone-my_browser-country-us:{PASSWORD}"
            "@brd.superproxy.io:9222"
        )

    async def test_custom_host_and_port(self):
        service, _ = _service(host="browser.example.com", port=1234)

        url = await service.resolve_connect_url("my_browser")

        assert url.endswith("@browser.example.com:1234")

    async def test_looked_up_password_is_percent_encoded(self):
        service, _ = _service({"/zone/passwords": (200, {"passwords": ["p/ss#1"]})})

        url = await service.resolve_connect_url("my_browser")

        assert url.endswith(":p%2Fss%231@brd.superproxy.io:9222")

    async def test_second_call_for_same_zone_makes_no_request(self):
        service, calls = _service()

        first = await service.resolve_connect_url("my_browser")
        requests_after_first = len(calls)
        second = await service.resolve_connect_url("my_browser", country="de")

        assert len(calls) == requests_after_first == 2
        assert second == first.replace("-zone-my_browser:", "-zone-my_browser-country-de:")

    async def test_another_zone_fetches_only_its_password(self):
        service, calls = _service(
            {"/zone/passwords": lambda params: (200, {"passwords": [f"pw_{params['zone']}"]})}
        )

        first = await service.resolve_connect_url("my_browser")
        second = await service.resolve_connect_url("other_browser")

        assert ":pw_my_browser@" in first
        assert ":pw_other_browser@" in second
        assert calls == [
            ("/status", None),
            ("/zone/passwords", {"zone": "my_browser"}),
            ("/zone/passwords", {"zone": "other_browser"}),
        ]

    async def test_success_path_does_not_list_zones(self):
        service, calls = _service()

        await service.resolve_connect_url("my_browser")

        assert "/zone/get_active_zones" not in _endpoints(calls)

    async def test_unknown_zone_lists_the_browser_api_zones(self):
        service, calls = _service({"/zone/passwords": (422, "Unknown zone")})

        with pytest.raises(ZoneError) as exc_info:
            await service.resolve_connect_url("nope")

        message = str(exc_info.value)
        assert "'nope' was not found" in message
        assert "my_browser, other_browser" in message
        assert "sdk_unlocker" not in message  # not a Browser API zone
        assert ZONES_PAGE in message
        assert exc_info.value.status_code == 422
        assert isinstance(exc_info.value.__cause__, APIError)
        assert _endpoints(calls)[-1] == "/zone/get_active_zones"

    async def test_unknown_zone_when_account_has_no_browser_api_zone(self):
        service, _ = _service(
            {
                "/zone/passwords": (422, "Unknown zone"),
                "/zone/get_active_zones": (200, [{"name": "sdk_unlocker", "type": "unblocker"}]),
            }
        )

        with pytest.raises(ZoneError, match="has no Browser API zone") as exc_info:
            await service.resolve_connect_url("nope")

        assert ZONES_PAGE in str(exc_info.value)

    async def test_unknown_zone_is_still_reported_when_the_listing_fails(self):
        service, _ = _service(
            {"/zone/passwords": (422, "Unknown zone"), "/zone/get_active_zones": (500, "boom")}
        )

        with pytest.raises(ZoneError) as exc_info:
            await service.resolve_connect_url("nope")

        message = str(exc_info.value)
        assert "'nope' was not found" in message
        assert "zones on this account" not in message
        assert ZONES_PAGE in message

    async def test_failed_lookup_is_not_cached(self):
        answers = iter([(422, "Unknown zone"), (200, {"passwords": [PASSWORD]})])
        service, _ = _service({"/zone/passwords": lambda params: next(answers)})

        with pytest.raises(ZoneError):
            await service.resolve_connect_url("my_browser")
        url = await service.resolve_connect_url("my_browser")

        assert f":{PASSWORD}@" in url

    async def test_forbidden_password_lookup_points_to_explicit_credentials(self):
        service, _ = _service({"/zone/passwords": (403, "Forbidden")})

        with pytest.raises(AuthenticationError) as exc_info:
            await service.resolve_connect_url("my_browser")

        message = str(exc_info.value)
        assert "'my_browser'" in message
        assert "browser_username" in message
        assert exc_info.value.status_code == 403

    async def test_rejected_token_passes_through_unchanged(self):
        """A 401 is about the token itself; the engine's error already explains it."""
        service, calls = _service({"/status": (401, "Unauthorized")})

        with pytest.raises(AuthenticationError) as exc_info:
            await service.resolve_connect_url("my_browser")

        assert exc_info.value.status_code == 401
        assert exc_info.value.__cause__ is None
        assert "browser_username" not in str(exc_info.value)
        assert _endpoints(calls) == ["/status"]

    async def test_server_error_propagates_as_api_error(self):
        service, calls = _service({"/zone/passwords": (500, "Internal error")})

        with pytest.raises(APIError) as exc_info:
            await service.resolve_connect_url("my_browser")

        assert exc_info.value.status_code == 500
        assert "/zone/get_active_zones" not in _endpoints(calls)

    async def test_rate_limit_propagates(self):
        service, _ = _service({"/zone/passwords": (429, "Too many requests")})

        with pytest.raises(RateLimitError):
            await service.resolve_connect_url("my_browser")

    async def test_zone_without_a_password(self):
        service, _ = _service({"/zone/passwords": (200, {"passwords": []})})

        with pytest.raises(ZoneError, match="returned no password"):
            await service.resolve_connect_url("my_browser")

    async def test_status_without_a_customer_id(self):
        service, calls = _service({"/status": (200, {"status": "active"})})

        with pytest.raises(APIError, match="customer id"):
            await service.resolve_connect_url("my_browser")

        assert _endpoints(calls) == ["/status"]

    @pytest.mark.parametrize("zone", ["", "   ", None])
    async def test_zone_is_required(self, zone):
        service, calls = _service()

        with pytest.raises(ValidationError, match="zone is required"):
            await service.resolve_connect_url(zone)

        assert calls == []

    async def test_needs_the_client_engine(self):
        with pytest.raises(ValidationError, match="client.browser.resolve_connect_url"):
            await BrowserService().resolve_connect_url("my_browser")

    async def test_password_never_appears_in_errors_or_repr(self):
        def passwords(params):
            return {
                "my_browser": (200, {"passwords": [PASSWORD]}),
                "nope": (422, "Unknown zone"),
                "denied": (403, "Forbidden"),
                "broken": (500, "Internal error"),
            }[params["zone"]]

        service, _ = _service({"/zone/passwords": passwords})
        assert PASSWORD in await service.resolve_connect_url("my_browser")  # now cached

        seen = [repr(service), str(service)]
        for zone in ("nope", "denied", "broken"):
            with pytest.raises((ZoneError, AuthenticationError, APIError)) as exc_info:
                await service.resolve_connect_url(zone)
            error = exc_info.value
            seen += [str(error), repr(error), str(error.raw), str(error.__cause__)]

        assert not [text for text in seen if PASSWORD in text]


# ---------------------------------------------------------------------------
# BrightDataClient.browser — wiring
# ---------------------------------------------------------------------------


class TestClientWiring:
    async def test_lookup_goes_through_the_client_engine(self):
        client = BrightDataClient(token="tok_1234567890")
        client.engine, calls = _engine(_routes())

        url = await client.browser.resolve_connect_url("my_browser", country="us")

        assert url == (
            f"wss://brd-customer-{CUSTOMER}-zone-my_browser-country-us:{PASSWORD}"
            "@brd.superproxy.io:9222"
        )
        assert _endpoints(calls) == ["/status", "/zone/passwords"]

    async def test_explicit_credentials_do_not_affect_the_lookup(self):
        client = BrightDataClient(
            token="tok_1234567890", browser_username="explicit-user", browser_password="explicit-pw"
        )
        client.engine, _ = _engine(_routes())

        assert (
            client.browser.get_connect_url()
            == "wss://explicit-user:explicit-pw@brd.superproxy.io:9222"
        )
        assert f"-zone-my_browser:{PASSWORD}@" in await client.browser.resolve_connect_url(
            "my_browser"
        )


# ---------------------------------------------------------------------------
# SyncBrightDataClient.browser — blocking wrapper
# ---------------------------------------------------------------------------


class TestSyncBrowserService:
    def test_resolve_connect_url_runs_the_coroutine(self):
        async_service = MagicMock()
        async_service.resolve_connect_url = AsyncMock(return_value="wss://looked-up")
        loop = asyncio.new_event_loop()
        try:
            sync_service = SyncBrowserService(async_service, loop.run_until_complete)
            assert sync_service.resolve_connect_url("my_browser", "us") == "wss://looked-up"
        finally:
            loop.close()
        async_service.resolve_connect_url.assert_awaited_once_with("my_browser", "us")

    def test_get_connect_url_delegates_without_the_loop(self):
        async_service = MagicMock()
        async_service.get_connect_url.return_value = "wss://explicit"
        run = MagicMock()

        assert SyncBrowserService(async_service, run).get_connect_url("gb") == "wss://explicit"

        async_service.get_connect_url.assert_called_once_with("gb")
        run.assert_not_called()

    def test_get_connect_url_works_before_the_client_is_entered(self):
        client = SyncBrightDataClient(
            token="tok_1234567890", browser_username="user", browser_password="pass"
        )
        assert client.browser.get_connect_url() == "wss://user:pass@brd.superproxy.io:9222"

    @pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
    def test_resolve_connect_url_needs_an_entered_client(self):
        client = SyncBrightDataClient(token="tok_1234567890")
        with pytest.raises(RuntimeError, match="not initialized"):
            client.browser.resolve_connect_url("my_browser")

    def test_returns_same_wrapper(self):
        client = SyncBrightDataClient(token="tok_1234567890")
        assert client.browser is client.browser
