"""Keep source links usable before they become event IDs or aliases."""

from urllib.parse import urlsplit


def is_event_url(value: object) -> bool:
    """Require an absolute HTTP(S) destination, never a temporary search link."""
    if not isinstance(value, str) or not value or "\\" in value:
        return False
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return False
        if parts.port == 0:  # Reading port also rejects malformed or out-of-range values.
            return False
    except ValueError:
        return False
    return not (parts.hostname.rstrip(".") == "search.brave.com" and parts.path.startswith("/go/"))
