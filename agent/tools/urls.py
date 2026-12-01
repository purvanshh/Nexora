"""Keep the agent's HTTP and browser tools inside the company app.

The check runs on the URL the client will actually request: `..` is collapsed by both
httpx and Chromium (`/mock/../api` becomes `/api`), so a textual prefix check is not
enough. Dot segments, encoded or not, are rejected outright.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

_DOT_SEGMENT = re.compile(r"(^|/)\.\.?(/|$)")


def confine(base_url: str, target: str) -> str:
    """Return the absolute URL for `target` (absolute or path) if it stays under `base_url`."""
    base = urlsplit(base_url.rstrip("/"))
    if target.startswith(("http://", "https://")):
        url = target
    else:
        url = base_url.rstrip("/") + ("" if target.startswith("/") else "/") + target
    parts = urlsplit(url)
    path = parts.path
    decoded = unquote(unquote(path))  # catch %2e%2e and %252e%252e
    if _DOT_SEGMENT.search(path) or _DOT_SEGMENT.search(decoded) or "\\" in decoded:
        raise ValueError(f"Refusing a path with '..' or '.' segments: {target}")
    same_origin = (parts.scheme, parts.hostname, parts.port) == (
        base.scheme,
        base.hostname,
        base.port,
    )
    base_path = base.path.rstrip("/")
    under_base = not base_path or path == base_path or path.startswith(base_path + "/")
    if not same_origin or not under_base:
        raise ValueError(f"Refusing a URL outside the company app ({base_url}): {target}")
    return url
