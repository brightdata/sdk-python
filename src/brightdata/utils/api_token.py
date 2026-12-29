"""
Rules for the API token: cleaning it, masking it, and wording a rejected sign-in.

Every place that resolves a token calls `clean_token`; every place that shows one
calls `mask_token`. A token is never refused for its shape: the only check made
before a request is whether the value can travel in an HTTP header at all.
"""

import json
import re
from typing import Optional, Tuple

from ..exceptions import ValidationError

KEYS_PAGE = "https://brightdata.com/cp/setting/users"

_PLACEHOLDER = re.compile(r"your|example|placeholder|changeme|xxx|[<>]", re.IGNORECASE)
_HEX_32 = re.compile(r"[0-9a-fA-F]{32}")


def unsendable_char(token: str) -> Optional[Tuple[int, str]]:
    """
    Find the first character that cannot be part of a token.

    A token is sent in the Authorization header, where only visible ASCII
    (0x21-0x7E) is possible. Returns the 1-based position and a description
    of the character, or None when the token can be sent.
    """
    for position, char in enumerate(token, start=1):
        if "!" <= char <= "~":
            continue
        if char in "\r\n":
            kind = "a line break"
        elif char == " ":
            kind = "a space"
        elif char == "\t":
            kind = "a tab"
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            kind = "a control character"
        else:
            kind = f"a non-ASCII character (U+{ord(char):04X})"
        return position, kind
    return None


def clean_token(value: Optional[str], origin: str) -> Optional[str]:
    """
    Trim a token read from `origin`.

    Returns None when the value is absent or blank, so the caller can try its
    next source.

    Raises:
        ValidationError: The value contains a character that cannot be sent.
            The message names the origin, the character and its position,
            never the value.
    """
    token = (value or "").strip()
    if not token:
        return None
    found = unsendable_char(token)
    if found:
        position, kind = found
        raise ValidationError(
            f"The API token from {origin} cannot be used: it contains {kind} at position "
            f"{position}. Copy the key again from {KEYS_PAGE}"
        )
    return token


def mask_token(token: str) -> str:
    """
    Enough of a token to recognise it, never enough to use it.

    What is shown shrinks with the length, so a short secret pasted in the
    token's place is not revealed.
    """
    if len(token) >= 20:
        return f"{token[:4]}****{token[-4:]}"
    if len(token) >= 9:
        return f"{token[:4]}****"
    return "****"


def token_hint(token: str) -> Optional[str]:
    """One possible explanation for a rejected token, read from its own characters only."""
    if _PLACEHOLDER.search(token):
        return "This looks like a placeholder, not a real API key."
    if _HEX_32.fullmatch(token):
        return (
            "This token is 32 hexadecimal characters. If your key has dashes, "
            "they may have been removed."
        )
    return None


def api_reason(text: str) -> str:
    """
    The API's own words for a refusal.

    Most endpoints answer in plain text; some answer with a JSON object whose
    `error` field holds the same words. The reason is quoted to the user, never
    interpreted: the wording for one token differs between endpoints.
    """
    reason = text
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, str) and error.strip():
                reason = error
    return " ".join(reason.split())[:200]


def auth_failure_message(status: int, reason: str, token: str, origin: Optional[str]) -> str:
    """
    The message for a token the API did not accept (HTTP 401).

    Says what the API answered, which token was sent (masked) and where it came
    from. Runs inside an error path, so it never raises.
    """
    lines = [f"Authentication failed (HTTP {status})" + (f": {reason}" if reason else "")]

    hint = None
    if isinstance(token, str):
        count = len(token)
        shown = f"Token: {mask_token(token)} ({count} character{'' if count == 1 else 's'})"
        hint = token_hint(token)
    else:
        shown = "Token: ****"
    lines.append(shown + (f", from {origin}." if origin else "."))

    if hint:
        lines.append(hint)
    lines.append(f"Check it against your keys: {KEYS_PAGE}")
    return "\n".join(lines)
