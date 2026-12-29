"""
A rejected or damaged API token says what is wrong with it.

Covers the token rules (clean, mask, hint, reason, message), the engine's 401
and 403 branches, token resolution in the client and in scrapers built on
their own, cleanup and logging when sign-in is refused on entry, and the
clients' printed form.

Engine and entry tests use the real AsyncEngine, the real zone check and the
real client entry; only the HTTP session's `request` is replaced.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from brightdata import BrightDataClient, SyncBrightDataClient
from brightdata.core.engine import AsyncEngine
from brightdata.exceptions import AuthenticationError, ValidationError
from brightdata.scrapers.amazon.scraper import AmazonScraper
from brightdata.scrapers.amazon.search import AmazonSearchScraper
from brightdata.utils.api_token import (
    KEYS_PAGE,
    api_reason,
    auth_failure_message,
    clean_token,
    mask_token,
    token_hint,
    unsendable_char,
)

# Made-up values in the shapes real keys have. None of them is a real key.
UUID_KEY = "7011aaaa-bbbb-4ccc-8ddd-eeeeffff3336"
HEX_64 = "ab12cd34" * 8
ENV_ORIGIN = "the BRIGHTDATA_API_TOKEN environment variable"

PLACEHOLDER_HINT = "This looks like a placeholder, not a real API key."
DASHES_HINT = "If your key has dashes, they may have been removed."


@pytest.fixture(autouse=True)
def no_ambient_token(monkeypatch):
    """client.py loads the repository's .env at import; keep a developer's token out."""
    monkeypatch.delenv("BRIGHTDATA_API_TOKEN", raising=False)
    monkeypatch.delenv("BRIGHTDATA_API_KEY", raising=False)
    monkeypatch.setattr("brightdata.client.read_cli_credentials", lambda: None)


def _response(status, body):
    response = AsyncMock()
    response.status = status
    response.text = AsyncMock(return_value=body)
    response.close = MagicMock()
    response.headers = {}
    return response


async def _rejection(engine, status, body, preserve=None):
    """Send one request through a real engine whose session answers `status` and `body`."""
    async with engine:
        engine._session.request = AsyncMock(return_value=_response(status, body))
        with pytest.raises(AuthenticationError) as caught:
            if preserve is None:
                async with engine.get("/zone/get_active_zones"):
                    pass
            else:
                async with engine.post(
                    "/search/company", json_data={}, preserve_error_response=preserve
                ):
                    pass
    return caught.value


# ---------------------------------------------------------------------------
# Token rules
# ---------------------------------------------------------------------------


class TestMaskToken:
    @pytest.mark.parametrize(
        "token, expected",
        [
            (UUID_KEY, "7011****3336"),
            (HEX_64, "ab12****cd34"),
            ("a" * 16 + "wxyz", "aaaa****wxyz"),  # 20: the shortest that shows both ends
            ("abcd" + "x" * 15, "abcd****"),  # 19
            ("pass12345678", "pass****"),  # 12: a password pasted by mistake
            ("abcdefghi", "abcd****"),  # 9
            ("abcdefgh", "****"),  # 8
            ("abc", "****"),
            ("", "****"),
        ],
    )
    def test_shows_less_as_the_value_gets_shorter(self, token, expected):
        assert mask_token(token) == expected

    @pytest.mark.parametrize("token", [UUID_KEY, HEX_64, "pass12345678", "abcdefghi"])
    def test_never_contains_the_value(self, token):
        assert token not in mask_token(token)


class TestUnsendableChar:
    @pytest.mark.parametrize(
        "token, expected",
        [
            ("abcd\nefgh", (5, "a line break")),
            ("abcd\refgh", (5, "a line break")),
            ("abcd efgh", (5, "a space")),
            ("abcd\tefgh", (5, "a tab")),
            ("abcd\x00efgh", (5, "a control character")),
            ("abcd​efgh", (5, "a non-ASCII character (U+200B)")),
            ("﻿abcdefgh", (1, "a non-ASCII character (U+FEFF)")),
            ("“abcdefgh”", (1, "a non-ASCII character (U+201C)")),
            ("abcdéfgh", (5, "a non-ASCII character (U+00E9)")),
        ],
    )
    def test_names_the_first_character_that_cannot_be_sent(self, token, expected):
        assert unsendable_char(token) == expected

    @pytest.mark.parametrize(
        "token",
        [UUID_KEY, HEX_64, "tok_1234567890", "secret-test-token", "your_token", "<your-token>"],
    )
    def test_accepts_any_visible_ascii(self, token):
        """No token is refused for its shape, placeholders included."""
        assert unsendable_char(token) is None


class TestCleanToken:
    @pytest.mark.parametrize("damage", ["\r", "\r\n", "\n", " ", "\t", "  \r\n"])
    def test_trims_what_surrounds_the_token(self, damage):
        assert clean_token(UUID_KEY + damage, ENV_ORIGIN) == UUID_KEY
        assert clean_token(damage + UUID_KEY, ENV_ORIGIN) == UUID_KEY

    @pytest.mark.parametrize("value", [None, "", "   ", "\r\n", "\t"])
    def test_absent_or_blank_is_none(self, value):
        assert clean_token(value, ENV_ORIGIN) is None

    def test_refusal_names_origin_character_and_position_never_the_value(self):
        damaged = UUID_KEY[:18] + "\n" + UUID_KEY[18:]
        with pytest.raises(ValidationError) as caught:
            clean_token(damaged, ENV_ORIGIN)
        message = str(caught.value)
        assert message.startswith(f"The API token from {ENV_ORIGIN} cannot be used")
        assert "a line break at position 19" in message
        assert message.endswith(f"Copy the key again from {KEYS_PAGE}")
        assert UUID_KEY[:18] not in message
        assert UUID_KEY[18:] not in message

    def test_a_pasted_bearer_prefix_is_reported_as_a_space(self):
        with pytest.raises(ValidationError, match="a space at position 7"):
            clean_token(f"Bearer {UUID_KEY}", "the `token` argument")


class TestTokenHint:
    @pytest.mark.parametrize(
        "token",
        [
            "your_token",
            "YOUR_API_TOKEN",
            "your-api-key",
            "your_api_key_here",
            "<your-token>",
            "<API_TOKEN>",
            "example_token_123",
            "placeholder",
            "changeme",
            "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        ],
    )
    def test_placeholder_spellings(self, token):
        assert token_hint(token) == PLACEHOLDER_HINT

    def test_32_hex_characters_may_be_a_key_without_its_dashes(self):
        hint = token_hint(UUID_KEY.replace("-", ""))
        assert hint.startswith("This token is 32 hexadecimal characters.")
        assert hint.endswith(DASHES_HINT)

    @pytest.mark.parametrize("token", [UUID_KEY, HEX_64, "tok_1234567890", "not-a-real-key-000"])
    def test_no_hint_for_an_ordinary_token(self, token):
        assert token_hint(token) is None


class TestApiReason:
    def test_plain_text(self):
        assert api_reason("Invalid credentials") == "Invalid credentials"

    def test_json_error_field(self):
        assert api_reason('{"error":"Invalid credentials","req_id":"r1"}') == "Invalid credentials"

    @pytest.mark.parametrize(
        "body",
        ['{"message":"nope"}', '{"error":{"code":1}}', '{"error":""}', '{"error": "Inval', "{oops"],
    )
    def test_any_other_body_is_quoted_as_it_is(self, body):
        assert api_reason(body) == body

    def test_empty_body(self):
        assert api_reason("") == ""

    def test_whitespace_is_collapsed_and_length_bounded(self):
        assert (
            api_reason("Access denied:\n   zone_not_found\r\n") == "Access denied: zone_not_found"
        )
        assert len(api_reason("x" * 500)) == 200
        assert len(api_reason('{"error":"' + "y" * 500 + '"}')) == 200


class TestAuthFailureMessage:
    def test_four_lines_when_there_is_a_hint(self):
        message = auth_failure_message(
            401, "Auth method is not supported", "your_token", ENV_ORIGIN
        )
        assert message.split("\n") == [
            "Authentication failed (HTTP 401): Auth method is not supported",
            f"Token: your**** (10 characters), from {ENV_ORIGIN}.",
            PLACEHOLDER_HINT,
            f"Check it against your keys: {KEYS_PAGE}",
        ]

    def test_three_lines_without_one(self):
        message = auth_failure_message(401, "Invalid credentials", UUID_KEY, "the `token` argument")
        assert message.split("\n") == [
            "Authentication failed (HTTP 401): Invalid credentials",
            "Token: 7011****3336 (36 characters), from the `token` argument.",
            f"Check it against your keys: {KEYS_PAGE}",
        ]

    def test_without_reason_or_origin(self):
        lines = auth_failure_message(401, "", UUID_KEY, None).split("\n")
        assert lines[0] == "Authentication failed (HTTP 401)"
        assert lines[1] == "Token: 7011****3336 (36 characters)."

    def test_singular_character(self):
        assert "(1 character)" in auth_failure_message(401, "", "x", None)

    @pytest.mark.parametrize("token", [UUID_KEY, HEX_64, "pass12345678", UUID_KEY.replace("-", "")])
    def test_never_contains_the_token(self, token):
        assert token not in auth_failure_message(401, "Invalid credentials", token, ENV_ORIGIN)

    @pytest.mark.parametrize("token", [None, 12345, b"bytes"])
    def test_never_raises_whatever_it_is_given(self, token):
        """It runs inside an error path: failing here would hide the 401."""
        lines = auth_failure_message(401, "Invalid credentials", token, None).split("\n")
        assert lines[0] == "Authentication failed (HTTP 401): Invalid credentials"
        assert lines[1] == "Token: ****."


# ---------------------------------------------------------------------------
# The engine: 401 and 403
# ---------------------------------------------------------------------------


class TestEngine401:
    async def test_placeholder(self):
        engine = AsyncEngine("your_token", token_origin=ENV_ORIGIN)
        error = await _rejection(engine, 401, "Auth method is not supported")
        assert str(error).split("\n") == [
            "Authentication failed (HTTP 401): Auth method is not supported",
            f"Token: your**** (10 characters), from {ENV_ORIGIN}.",
            PLACEHOLDER_HINT,
            f"Check it against your keys: {KEYS_PAGE}",
        ]

    async def test_key_without_its_dashes(self):
        engine = AsyncEngine(UUID_KEY.replace("-", ""), token_origin=ENV_ORIGIN)
        lines = str(await _rejection(engine, 401, "Invalid credentials")).split("\n")
        assert lines[1] == f"Token: 7011****3336 (32 characters), from {ENV_ORIGIN}."
        assert lines[2].endswith(DASHES_HINT)

    async def test_wrong_key_gets_no_hint(self):
        engine = AsyncEngine(UUID_KEY, token_origin="the `token` argument")
        assert str(await _rejection(engine, 401, "Invalid credentials")).split("\n") == [
            "Authentication failed (HTTP 401): Invalid credentials",
            "Token: 7011****3336 (36 characters), from the `token` argument.",
            f"Check it against your keys: {KEYS_PAGE}",
        ]

    @pytest.mark.parametrize("preserve", [False, True])
    async def test_reason_is_read_from_a_json_body(self, preserve):
        """Bright Search answers a rejected token with JSON, not plain text."""
        body = '{"error":"Invalid credentials","req_id":"r123"}'
        error = await _rejection(AsyncEngine(UUID_KEY), 401, body, preserve=preserve)
        assert str(error).split("\n")[0] == "Authentication failed (HTTP 401): Invalid credentials"
        assert error.raw == body
        if preserve:
            assert error.req_id == "r123"
            assert error.response_json == {"error": "Invalid credentials", "req_id": "r123"}

    async def test_type_and_attributes_are_unchanged(self):
        error = await _rejection(AsyncEngine(UUID_KEY), 401, "Invalid credentials")
        assert isinstance(error, AuthenticationError)
        assert error.status_code == 401
        assert error.method == "GET"
        assert error.url.endswith("/zone/get_active_zones")
        assert error.raw == "Invalid credentials"
        assert error.retryable is False

    async def test_engine_built_without_an_origin(self):
        lines = str(await _rejection(AsyncEngine(UUID_KEY), 401, "Invalid credentials")).split("\n")
        assert lines[1] == "Token: 7011****3336 (36 characters)."

    async def test_empty_body(self):
        lines = str(await _rejection(AsyncEngine(UUID_KEY), 401, "")).split("\n")
        assert lines[0] == "Authentication failed (HTTP 401)"

    async def test_full_token_appears_nowhere(self):
        error = await _rejection(
            AsyncEngine(UUID_KEY, token_origin=ENV_ORIGIN), 401, "Invalid credentials"
        )
        for text in (str(error), repr(error), error.raw, error.message):
            assert UUID_KEY not in text


class TestEngine403:
    async def test_shows_the_api_reason_and_nothing_about_the_token(self):
        """A 403 is not necessarily the token: an unknown zone answers 403 too."""
        engine = AsyncEngine(UUID_KEY, token_origin=ENV_ORIGIN)
        error = await _rejection(engine, 403, "Access denied: zone_not_found")
        assert str(error) == "The API refused the request (HTTP 403): Access denied: zone_not_found"
        assert error.status_code == 403
        assert error.raw == "Access denied: zone_not_found"

    async def test_no_token_details_for_a_placeholder_either(self):
        error = await _rejection(
            AsyncEngine("your_token", token_origin=ENV_ORIGIN), 403, "Forbidden"
        )
        message = str(error)
        assert "Token:" not in message
        assert "placeholder" not in message
        assert KEYS_PAGE not in message

    async def test_empty_body(self):
        error = await _rejection(AsyncEngine(UUID_KEY), 403, "")
        assert str(error) == "The API refused the request (HTTP 403)"


# ---------------------------------------------------------------------------
# Where a token is resolved
# ---------------------------------------------------------------------------


class TestClientTokenResolution:
    def test_argument(self):
        client = BrightDataClient(token=f"  {UUID_KEY}\r\n")
        assert client.token == UUID_KEY
        assert client.auth_source == "param"
        assert client.engine._token_origin == "the `token` argument"

    def test_first_env_var(self, monkeypatch):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", UUID_KEY + "\r")
        client = BrightDataClient()
        assert client.token == UUID_KEY
        assert client.auth_source == "env"
        assert client.engine._token_origin == "the BRIGHTDATA_API_TOKEN environment variable"

    def test_second_env_var(self, monkeypatch):
        monkeypatch.setenv("BRIGHTDATA_API_KEY", UUID_KEY + "\r\n")
        client = BrightDataClient()
        assert client.token == UUID_KEY
        assert client.auth_source == "env"
        assert client.engine._token_origin == "the BRIGHTDATA_API_KEY environment variable"

    def test_cli_login(self, monkeypatch):
        monkeypatch.setattr("brightdata.client.read_cli_credentials", lambda: UUID_KEY + "\n")
        client = BrightDataClient()
        assert client.token == UUID_KEY
        assert client.auth_source == "cli_credentials"
        assert client.engine._token_origin == "the Bright Data CLI login"

    def test_first_env_var_wins_over_the_second(self, monkeypatch):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", UUID_KEY)
        monkeypatch.setenv("BRIGHTDATA_API_KEY", HEX_64)
        assert BrightDataClient().token == UUID_KEY

    @pytest.mark.parametrize("blank", ["", "   ", "\r\n"])
    def test_blank_env_var_counts_as_absent(self, monkeypatch, blank):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", blank)
        monkeypatch.setenv("BRIGHTDATA_API_KEY", UUID_KEY)
        client = BrightDataClient()
        assert client.token == UUID_KEY
        assert client.engine._token_origin == "the BRIGHTDATA_API_KEY environment variable"

    def test_blank_everywhere_is_the_no_token_error(self, monkeypatch):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", "  ")
        monkeypatch.setenv("BRIGHTDATA_API_KEY", "\r\n")
        with pytest.raises(ValidationError, match="API token required but not found"):
            BrightDataClient()

    def test_line_break_in_the_argument(self):
        with pytest.raises(ValidationError, match="the `token` argument cannot be used"):
            BrightDataClient(token=UUID_KEY[:18] + "\n" + UUID_KEY[18:])

    @pytest.mark.parametrize("name", ["BRIGHTDATA_API_TOKEN", "BRIGHTDATA_API_KEY"])
    def test_line_break_in_an_env_var(self, monkeypatch, name):
        monkeypatch.setenv(name, UUID_KEY[:18] + "\r\n" + UUID_KEY[18:])
        with pytest.raises(ValidationError) as caught:
            BrightDataClient()
        assert f"the {name} environment variable cannot be used" in str(caught.value)
        assert "a line break at position 19" in str(caught.value)

    def test_line_break_in_the_cli_login(self, monkeypatch):
        monkeypatch.setattr(
            "brightdata.client.read_cli_credentials", lambda: UUID_KEY[:18] + "\n" + UUID_KEY[18:]
        )
        with pytest.raises(ValidationError, match="the Bright Data CLI login cannot be used"):
            BrightDataClient()

    @pytest.mark.parametrize(
        "token",
        [
            UUID_KEY,
            HEX_64,
            "tok_1234567890",
            "tok_1234567890_abcde",
            "secret-test-token",
            "your_token",
        ],
    )
    def test_no_token_is_refused_for_its_shape(self, token):
        """Placeholders included: the API says what is wrong with them, not a format rule."""
        assert BrightDataClient(token=token).token == token


@pytest.mark.parametrize("scraper_class", [AmazonScraper, AmazonSearchScraper])
class TestScraperTokenResolution:
    """Scrapers built on their own resolve the token themselves, with the same rules."""

    def test_env_token_is_trimmed(self, monkeypatch, scraper_class):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", UUID_KEY + "\r")
        scraper = scraper_class()
        assert scraper.bearer_token == UUID_KEY
        assert scraper.engine.bearer_token == UUID_KEY
        assert scraper.engine._token_origin == "the BRIGHTDATA_API_TOKEN environment variable"

    def test_argument_is_trimmed(self, scraper_class):
        scraper = scraper_class(bearer_token=f" {UUID_KEY}\n")
        assert scraper.bearer_token == UUID_KEY
        assert scraper.engine._token_origin == "the `bearer_token` argument"

    @pytest.mark.parametrize("blank", ["   ", "\r\n"])
    def test_blank_env_var_is_not_a_token(self, monkeypatch, scraper_class, blank):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", blank)
        with pytest.raises(ValidationError, match="Bearer token required"):
            scraper_class()

    def test_line_break_is_refused(self, monkeypatch, scraper_class):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", UUID_KEY[:18] + "\n" + UUID_KEY[18:])
        with pytest.raises(ValidationError, match="a line break at position 19"):
            scraper_class()

    def test_engine_from_the_client_is_left_alone(self, scraper_class):
        engine = AsyncEngine(UUID_KEY, token_origin="the `token` argument")
        scraper = scraper_class(bearer_token=UUID_KEY, engine=engine)
        assert scraper.engine is engine
        assert engine._token_origin == "the `token` argument"


# ---------------------------------------------------------------------------
# A refused sign-in on entry (the default first run)
# ---------------------------------------------------------------------------


async def _enter_refused(client, status, body):
    """Real client entry and real zone check; the session answers `status` and `body`."""
    await client.engine.__aenter__()  # idempotent: client entry reuses this session
    session = client.engine._session
    session.request = AsyncMock(return_value=_response(status, body))
    with pytest.raises(AuthenticationError) as caught:
        await client.__aenter__()
    return caught.value, session


class TestFailedEntry:
    async def test_entry_closes_the_session_it_opened(self):
        client = BrightDataClient(token=UUID_KEY)
        error, session = await _enter_refused(client, 401, "Invalid credentials")
        assert client.engine._session is None
        assert session.closed
        assert error.status_code == 401
        assert str(error).startswith("Authentication failed (HTTP 401): Invalid credentials")

    async def test_the_message_names_the_env_var(self, monkeypatch):
        monkeypatch.setenv("BRIGHTDATA_API_TOKEN", "your_token")
        error, _ = await _enter_refused(BrightDataClient(), 401, "Auth method is not supported")
        assert f"from {ENV_ORIGIN}." in str(error)
        assert PLACEHOLDER_HINT in str(error)


class TestZoneLog:
    """The zone check must not say "lacks required permissions" about a rejected token."""

    async def test_silent_for_a_401(self, caplog):
        with caplog.at_level(logging.DEBUG):
            await _enter_refused(BrightDataClient(token=UUID_KEY), 401, "Invalid credentials")
        assert not [r for r in caplog.records if "permissions" in r.getMessage()]

    async def test_still_logged_for_a_403(self, caplog):
        with caplog.at_level(logging.DEBUG):
            error, _ = await _enter_refused(BrightDataClient(token=UUID_KEY), 403, "Forbidden")
        assert error.status_code == 403
        assert [r for r in caplog.records if "ZONE CREATION BLOCKED" in r.getMessage()]


# ---------------------------------------------------------------------------
# The clients' printed form
# ---------------------------------------------------------------------------


class TestPrintedForm:
    @pytest.mark.parametrize("client_class", [BrightDataClient, SyncBrightDataClient])
    @pytest.mark.parametrize(
        "token, preview",
        [(UUID_KEY, "7011****3336"), ("pass12345678", "pass****"), ("abcdefghij", "abcd****")],
    )
    def test_repr_shows_the_mask_and_never_the_token(self, client_class, token, preview):
        printed = repr(client_class(token=token))
        assert f"token={preview} " in printed
        assert token not in printed
